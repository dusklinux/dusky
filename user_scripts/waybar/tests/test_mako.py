"""Exercise waybar/mako.sh and rofi/rofi_mako.sh filtering with stub commands."""
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest

SCRIPT = Path(__file__).resolve().parents[1] / "mako.sh"
ROFI_SCRIPT = Path(__file__).resolve().parents[2] / "rofi/rofi_mako.sh"
DEFAULT_IGNORED_TOML = (
    Path(__file__).resolve().parents[2] / "dusky/dusky_tray/ignored_apps.toml"
)


class MakoCounterTests(unittest.TestCase):
    def build_env(
        self,
        root: Path,
        *,
        active=None,
        history=None,
        mode: str = "default",
        ignored_toml: str | None = None,
        local_share_ignored_toml: str | None = None,
        blacklist: str | None = None,
    ) -> dict[str, str]:
        bin_dir = root / "bin"
        bin_dir.mkdir(exist_ok=True)
        runtime_dir = root / "runtime"
        runtime_dir.mkdir(exist_ok=True)
        config_dir = root / "config"
        config_dir.mkdir(exist_ok=True)
        home_dir = root / "home"
        home_dir.mkdir(exist_ok=True)

        if ignored_toml is not None:
            toml_path = config_dir / "dusky/tray/ignored_apps.toml"
            toml_path.parent.mkdir(parents=True, exist_ok=True)
            toml_path.write_text(ignored_toml, encoding="utf-8")

        if local_share_ignored_toml is not None:
            local_path = home_dir / ".local/share/dusky/dusky_tray/ignored_apps.toml"
            local_path.parent.mkdir(parents=True, exist_ok=True)
            local_path.write_text(local_share_ignored_toml, encoding="utf-8")

        if blacklist is not None:
            (runtime_dir / "mako_rofi_blacklist").write_text(
                blacklist, encoding="utf-8"
            )

        if shutil.which("timeout") is None:
            timeout_stub = bin_dir / "timeout"
            timeout_stub.write_text('#!/bin/sh\nshift\nexec "$@"\n', encoding="utf-8")
            timeout_stub.chmod(0o755)

        active_file = root / "active.json"
        history_file = root / "history.json"
        mode_file = root / "mode.txt"
        active_file.write_text(
            json.dumps([] if active is None else active), encoding="utf-8"
        )
        history_file.write_text(
            json.dumps([] if history is None else history), encoding="utf-8"
        )
        mode_file.write_text(mode + "\n", encoding="utf-8")

        makoctl_stub = bin_dir / "makoctl"
        makoctl_stub.write_text(
            "#!/bin/sh\n"
            'case "$1" in\n'
            f'  list) cat "{active_file}" ;;\n'
            f'  history) cat "{history_file}" ;;\n'
            f'  mode) cat "{mode_file}" ;;\n'
            "esac\n",
            encoding="utf-8",
        )
        makoctl_stub.chmod(0o755)

        systemctl_stub = bin_dir / "systemctl"
        systemctl_stub.write_text("#!/bin/sh\nexit 1\n", encoding="utf-8")
        systemctl_stub.chmod(0o755)

        rofi_log = root / "rofi_input.bin"
        rofi_stub = bin_dir / "rofi"
        rofi_stub.write_text(
            f'#!/bin/sh\ncat > "{rofi_log}"\nexit 1\n', encoding="utf-8"
        )
        rofi_stub.chmod(0o755)

        notify_log = root / "notify_calls.txt"
        notify_stub = bin_dir / "notify-send"
        notify_stub.write_text(
            f'#!/bin/sh\nprintf "%s\\n" "$*" >> "{notify_log}"\n',
            encoding="utf-8",
        )
        notify_stub.chmod(0o755)

        return os.environ | {
            "PATH": f"{bin_dir}:{os.environ['PATH']}",
            "HOME": str(home_dir),
            "XDG_CONFIG_HOME": str(config_dir),
            "XDG_RUNTIME_DIR": str(runtime_dir),
        }

    def test_empty_menu_notice_and_toml_ignored_apps_are_not_counted(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            history = {
                "data": [[
                    {
                        "id": 1,
                        "app_name": "notify-send",
                        "summary": "󰎟 Notifications",
                        "body": "No notifications in buffer.",
                    },
                    {
                        "id": 2,
                        "app_name": "notify-send",
                        "summary": "󰎟 Notifications",
                        "body": "No notifications in buffer.",
                    },
                    {
                        "id": 3,
                        "app_name": "matugen-theme",
                        "summary": "Theme Updated",
                        "body": "Applied",
                    },
                    {
                        "id": 4,
                        "app_name": "dusky-glance-custom",
                        "summary": "Glance",
                        "body": "Wildcard match",
                    },
                    {
                        "id": 5,
                        "app_name": "dusky-fav-wal",
                        "summary": "Wallpaper",
                        "body": "Saved",
                    },
                ]]
            }
            env = self.build_env(
                root,
                history=history,
                ignored_toml=DEFAULT_IGNORED_TOML.read_text(encoding="utf-8"),
            )
            result = subprocess.run(
                ["bash", str(SCRIPT)],
                env=env,
                capture_output=True,
                text=True,
                timeout=5,
                check=True,
            )
            payload = json.loads(result.stdout)
            expected = {"text": "󰂚", "tooltip": "No notifications", "class": "empty"}
            self.assertEqual(payload, expected)

    def test_visible_notifications_dedup_blacklist_and_modes(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            active = {
                "data": [[
                    {
                        "id": 10,
                        "app_name": "Signal",
                        "summary": "New message",
                        "body": "Hello",
                    },
                    {
                        "id": 11,
                        "app_name": "notify-send",
                        "summary": "󰎟 Notifications",
                        "body": "No notifications in buffer.",
                    },
                ]]
            }
            history = {
                "data": [[
                    {
                        "id": 10,
                        "app_name": "Signal",
                        "summary": "New message",
                        "body": "Hello",
                    },
                    {
                        "id": 12,
                        "app_name": "Mail",
                        "summary": "Dismissed item",
                        "body": "Hidden by blacklist",
                    },
                    {
                        "id": 13,
                        "app_name": "Mail",
                        "summary": "",
                        "body": "Empty summary",
                    },
                    {
                        "id": 14,
                        "app_name": "matugen-theme",
                        "summary": "Theme Updated",
                        "body": "Ignored by TOML",
                    },
                ]]
            }
            env = self.build_env(
                root,
                active=active,
                history=history,
                ignored_toml=DEFAULT_IGNORED_TOML.read_text(encoding="utf-8"),
                blacklist="12\n",
            )
            horizontal = json.loads(
                subprocess.run(
                    ["bash", str(SCRIPT), "--horizontal"],
                    env=env,
                    capture_output=True,
                    text=True,
                    timeout=5,
                    check=True,
                ).stdout
            )
            self.assertEqual(
                horizontal,
                {
                    "text": "󰂚 1",
                    "tooltip": "1 pending notifications",
                    "class": "pending",
                },
            )

            vertical = json.loads(
                subprocess.run(
                    ["bash", str(SCRIPT), "--vertical"],
                    env=env,
                    capture_output=True,
                    text=True,
                    timeout=5,
                    check=True,
                ).stdout
            )
            self.assertEqual(vertical["class"], "pending")
            self.assertEqual(vertical["tooltip"], "1 pending notifications")

            dnd_env = self.build_env(
                root,
                active=active,
                history=history,
                mode="do-not-disturb",
                ignored_toml=DEFAULT_IGNORED_TOML.read_text(encoding="utf-8"),
                blacklist="12\n",
            )
            dnd = json.loads(
                subprocess.run(
                    ["bash", str(SCRIPT)],
                    env=dnd_env,
                    capture_output=True,
                    text=True,
                    timeout=5,
                    check=True,
                ).stdout
            )
            self.assertEqual(
                dnd,
                {
                    "text": "󰂛 1",
                    "tooltip": "Do Not Disturb (1 pending)",
                    "class": "dnd-pending",
                },
            )

    def test_custom_ignored_apps_toml_replaces_hardcoded_list(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            history = [
                {"id": 1, "app_name": "custom-app", "summary": "Ignored exact"},
                {"id": 2, "app_name": "my-prefix-alert", "summary": "Ignored prefix"},
                {"id": 3, "app_name": "Spotify", "summary": "Now playing"},
            ]
            custom_toml = '[ignored]\napps = ["custom-app", "my-prefix*"]\n'
            env = self.build_env(root, history=history, ignored_toml=custom_toml)
            payload = json.loads(
                subprocess.run(
                    ["bash", str(SCRIPT)],
                    env=env,
                    capture_output=True,
                    text=True,
                    timeout=5,
                    check=True,
                ).stdout
            )
            self.assertEqual(
                payload,
                {
                    "text": "󰂚 1",
                    "tooltip": "1 pending notifications",
                    "class": "pending",
                },
            )

    def test_no_xdg_copy_falls_back_to_local_share_and_shipped_defaults(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            history = [
                {"id": 1, "app_name": "Spotify", "summary": "Now playing"},
                {"id": 2, "app_name": "matugen-theme", "summary": "Theme Updated"},
                {"id": 3, "app_name": "local-only-app", "summary": "Local ignore"},
            ]
            local_env = self.build_env(
                root,
                history=history,
                ignored_toml=None,
                local_share_ignored_toml='[ignored]\napps = ["local-only-app"]\n',
            )
            local_payload = json.loads(
                subprocess.run(
                    ["bash", str(SCRIPT)],
                    env=local_env,
                    capture_output=True,
                    text=True,
                    timeout=5,
                    check=True,
                ).stdout
            )
            self.assertEqual(local_payload["text"], "󰂚 2")

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            history = [
                {"id": 1, "app_name": "Spotify", "summary": "Now playing"},
                {"id": 2, "app_name": "OSD", "summary": "Volume"},
                {"id": 3, "app_name": "matugen-theme", "summary": "Theme Updated"},
                {"id": 4, "app_name": "dusky-glance-custom", "summary": "Glance"},
            ]
            shipped_env = self.build_env(root, history=history, ignored_toml=None)
            shipped_payload = json.loads(
                subprocess.run(
                    ["bash", str(SCRIPT)],
                    env=shipped_env,
                    capture_output=True,
                    text=True,
                    timeout=5,
                    check=True,
                ).stdout
            )
            self.assertEqual(shipped_payload["class"], "empty")

    def test_malformed_or_empty_xdg_ignored_apps_toml_falls_back_safely(self):
        cases = (
            ("empty-list", "[ignored]\napps = []\n", 1),
            ("invalid-toml", "[ignored\napps = [", 1),
            ("non-list-apps", '[ignored]\napps = "matugen-theme"\n', 1),
            ("mixed-types", '[ignored]\napps = [123, "matugen-theme"]\n', 0),
        )
        for label, toml_text, want_count in cases:
            with self.subTest(case=label), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                history = [
                    {
                        "id": 1,
                        "app_name": "notify-send",
                        "summary": "󰎟 Notifications",
                        "body": "No notifications in buffer.",
                    },
                    {
                        "id": 2,
                        "app_name": "matugen-theme",
                        "summary": "Theme Updated",
                    },
                ]
                env = self.build_env(root, history=history, ignored_toml=toml_text)
                payload = json.loads(
                    subprocess.run(
                        ["bash", str(SCRIPT)],
                        env=env,
                        capture_output=True,
                        text=True,
                        timeout=5,
                        check=True,
                    ).stdout
                )
                expected_class = "empty" if want_count == 0 else "pending"
                self.assertEqual(payload["class"], expected_class)

    def test_counter_and_rofi_menu_agree_on_filtering_fallback_and_legacy_app_name(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            hidden_only = {
                "data": [[
                    {
                        "id": 1,
                        "app_name": "notify-send",
                        "summary": "󰎟 Notifications",
                        "body": "No notifications in buffer.",
                    },
                    {
                        "id": 2,
                        "app-name": "matugen-theme",
                        "summary": "Legacy hyphenated app-name",
                        "body": "Applied",
                    },
                    {
                        "id": 3,
                        "app_name": "dusky-glance-timer",
                        "summary": "Timer",
                        "body": "Wildcard",
                    },
                    {
                        "id": 4,
                        "app_name": "Mail",
                        "summary": "Dismissed",
                        "body": "Blacklisted",
                    },
                ]]
            }
            env = self.build_env(
                root,
                history=hidden_only,
                ignored_toml=None,
                local_share_ignored_toml=DEFAULT_IGNORED_TOML.read_text(
                    encoding="utf-8"
                ),
                blacklist="4\n",
            )
            counter = json.loads(
                subprocess.run(
                    ["bash", str(SCRIPT)],
                    env=env,
                    capture_output=True,
                    text=True,
                    timeout=5,
                    check=True,
                ).stdout
            )
            subprocess.run(
                ["bash", str(ROFI_SCRIPT)],
                env=env,
                capture_output=True,
                text=True,
                timeout=5,
                check=True,
            )
            self.assertEqual(counter["class"], "empty")
            self.assertFalse((root / "rofi_input.bin").exists())
            self.assertIn(
                "No notifications in buffer.",
                (root / "notify_calls.txt").read_text(encoding="utf-8"),
            )

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            mixed = {
                "data": [[
                    {
                        "id": 1,
                        "app_name": "notify-send",
                        "summary": "󰎟 Notifications",
                        "body": "No notifications in buffer.",
                    },
                    {
                        "id": 2,
                        "app-name": "matugen-theme",
                        "summary": "Ignored legacy",
                        "body": "Applied",
                    },
                    {
                        "id": 3,
                        "app_name": "Signal",
                        "summary": "First visible",
                        "body": "Hi",
                    },
                    {
                        "id": 4,
                        "app-name": "Calendar",
                        "summary": "Second visible",
                        "body": "Meeting",
                    },
                ]]
            }
            env = self.build_env(
                root,
                history=mixed,
                ignored_toml=DEFAULT_IGNORED_TOML.read_text(encoding="utf-8"),
            )
            counter = json.loads(
                subprocess.run(
                    ["bash", str(SCRIPT)],
                    env=env,
                    capture_output=True,
                    text=True,
                    timeout=5,
                    check=True,
                ).stdout
            )
            subprocess.run(
                ["bash", str(ROFI_SCRIPT)],
                env=env,
                capture_output=True,
                text=True,
                timeout=5,
                check=True,
            )
            rofi_items = [
                row
                for row in (root / "rofi_input.bin")
                .read_text(encoding="utf-8")
                .split("\x1e")
                if row
            ]
            self.assertEqual(counter["text"], f"󰂚 {len(rofi_items)}")
            self.assertEqual(len(rofi_items), 2)
            self.assertIn("[Calendar]", "\n".join(rofi_items))

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            flat_data_object = {
                "data": [
                    {
                        "id": 1,
                        "app_name": "notify-send",
                        "summary": "󰎟 Notifications",
                        "body": "No notifications in buffer.",
                    },
                    {
                        "id": 2,
                        "app_name": "matugen-theme",
                        "summary": "Ignored theme",
                        "body": "Applied",
                    },
                    {
                        "id": 3,
                        "app_name": "Signal",
                        "summary": "Flat data visible",
                        "body": "Hello",
                    },
                ]
            }
            env = self.build_env(
                root,
                active=flat_data_object,
                history={"data": []},
                ignored_toml=DEFAULT_IGNORED_TOML.read_text(encoding="utf-8"),
            )
            counter = json.loads(
                subprocess.run(
                    ["bash", str(SCRIPT)],
                    env=env,
                    capture_output=True,
                    text=True,
                    timeout=5,
                    check=True,
                ).stdout
            )
            subprocess.run(
                ["bash", str(ROFI_SCRIPT)],
                env=env,
                capture_output=True,
                text=True,
                timeout=5,
                check=True,
            )
            rofi_items = [
                row
                for row in (root / "rofi_input.bin")
                .read_text(encoding="utf-8")
                .split("\x1e")
                if row
            ]
            self.assertEqual(counter["text"], "󰂚 1")
            self.assertEqual(len(rofi_items), 1)
            self.assertIn("Flat data visible", rofi_items[0])

    def test_rofi_select_active_notification_with_empty_app_name_invokes_action(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            active = {
                "data": [[
                    {
                        "id": 7,
                        "app_name": "",
                        "summary": "Anonymous alert",
                        "body": "Click to open",
                    },
                    {
                        "id": 6,
                        "app_name": "Signal",
                        "summary": "Older message",
                        "body": "Second row",
                    },
                ]]
            }
            env = self.build_env(
                root,
                active=active,
                history={"data": [[]]},
                ignored_toml=DEFAULT_IGNORED_TOML.read_text(encoding="utf-8"),
            )
            mako_calls = root / "makoctl_calls.txt"
            makoctl_stub = root / "bin/makoctl"
            makoctl_stub.write_text(
                "#!/bin/sh\n"
                'case "$1" in\n'
                f'  list) cat "{root / "active.json"}" ;;\n'
                f'  history) cat "{root / "history.json"}" ;;\n'
                f'  mode) cat "{root / "mode.txt"}" ;;\n'
                f'  *) printf "%s\\n" "$*" >> "{mako_calls}" ;;\n'
                "esac\n",
                encoding="utf-8",
            )
            makoctl_stub.chmod(0o755)
            rofi_stub = root / "bin/rofi"
            rofi_stub.write_text(
                f'#!/bin/sh\ncat > "{root / "rofi_input.bin"}"\nprintf "0\\n"\n',
                encoding="utf-8",
            )
            rofi_stub.chmod(0o755)

            subprocess.run(
                ["bash", str(ROFI_SCRIPT)],
                env=env,
                capture_output=True,
                text=True,
                timeout=5,
                check=True,
            )
            rofi_items = [
                row
                for row in (root / "rofi_input.bin")
                .read_text(encoding="utf-8")
                .split("\x1e")
                if row
            ]
            self.assertEqual(len(rofi_items), 2)
            self.assertIn("Anonymous alert", rofi_items[0])
            self.assertIn("Click to open", rofi_items[0])
            calls = mako_calls.read_text(encoding="utf-8").splitlines()
            self.assertIn("invoke -n 7 default", calls)
            self.assertIn("dismiss -n 7", calls)
            blacklist = (root / "runtime/mako_rofi_blacklist").read_text(
                encoding="utf-8"
            ).splitlines()
            self.assertEqual(blacklist, ["7"])

    def test_home_config_fallback_when_xdg_config_home_unset(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            home_toml = root / "home/.config/dusky/tray/ignored_apps.toml"
            home_toml.parent.mkdir(parents=True, exist_ok=True)
            home_toml.write_text(
                DEFAULT_IGNORED_TOML.read_text(encoding="utf-8"),
                encoding="utf-8",
            )
            history = [
                {
                    "id": 1,
                    "app_name": "matugen-theme",
                    "summary": "Theme Updated",
                },
            ]
            env = self.build_env(root, history=history, ignored_toml=None)
            env.pop("XDG_CONFIG_HOME", None)
            payload = json.loads(
                subprocess.run(
                    ["bash", str(SCRIPT)],
                    env=env,
                    capture_output=True,
                    text=True,
                    timeout=5,
                    check=True,
                ).stdout
            )
            self.assertEqual(payload["class"], "empty")

            rel_toml = root / "rel_cfg/dusky/tray/ignored_apps.toml"
            rel_toml.parent.mkdir(parents=True, exist_ok=True)
            rel_toml.write_text('[ignored]\napps = ["Signal"]\n', encoding="utf-8")
            rel_env = self.build_env(root, history=history, ignored_toml=None)
            rel_env["XDG_CONFIG_HOME"] = "rel_cfg"
            rel_counter = json.loads(
                subprocess.run(
                    ["bash", str(SCRIPT)],
                    cwd=root,
                    env=rel_env,
                    capture_output=True,
                    text=True,
                    timeout=5,
                    check=True,
                ).stdout
            )
            subprocess.run(
                ["bash", str(ROFI_SCRIPT)],
                cwd=root,
                env=rel_env,
                capture_output=True,
                text=True,
                timeout=5,
                check=True,
            )
            self.assertEqual(rel_counter["class"], "empty")
            self.assertFalse((root / "rofi_input.bin").exists())

    def test_same_title_notifications_from_other_apps_or_bodies_remain_counted_and_shown(
        self,
    ):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            history = {
                "data": [[
                    {
                        "id": 1,
                        "app_name": "notify-send",
                        "summary": "󰎟 Notifications",
                        "body": "No notifications in buffer.",
                    },
                    {
                        "id": 2,
                        "app_name": "Signal",
                        "summary": "󰎟 Notifications",
                        "body": "No notifications in buffer.",
                    },
                    {
                        "id": 3,
                        "app_name": "notify-send",
                        "summary": "󰎟 Notifications",
                        "body": "Check your inbox",
                    },
                ]]
            }
            env = self.build_env(
                root,
                history=history,
                ignored_toml=DEFAULT_IGNORED_TOML.read_text(encoding="utf-8"),
            )
            counter = json.loads(
                subprocess.run(
                    ["bash", str(SCRIPT)],
                    env=env,
                    capture_output=True,
                    text=True,
                    timeout=5,
                    check=True,
                ).stdout
            )
            subprocess.run(
                ["bash", str(ROFI_SCRIPT)],
                env=env,
                capture_output=True,
                text=True,
                timeout=5,
                check=True,
            )
            rofi_items = [
                row
                for row in (root / "rofi_input.bin")
                .read_text(encoding="utf-8")
                .split("\x1e")
                if row
            ]
            self.assertEqual(counter["text"], "󰂚 2")
            self.assertEqual(len(rofi_items), 2)
            joined = "\n".join(rofi_items)
            self.assertIn("[Signal]", joined)
            self.assertIn("Check your inbox", joined)
