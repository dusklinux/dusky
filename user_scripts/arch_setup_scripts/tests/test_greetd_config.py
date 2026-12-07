"""Exercise the real pure serializer without modifying PAM or starting a greeter."""
import ast
import json
import os
from pathlib import Path
import re
import shlex
import subprocess
import tempfile
import tomllib
import unittest

SCRIPT = Path(__file__).resolve().parents[1] / 'scripts/127_pam_keyring_greetd.py'


class GreetdConfig(unittest.TestCase):
    def render(self, directory, mode='password', previous=None, *, force_tuigreet=False):
        path = Path(directory) / 'config.toml'
        if previous is not None:
            path.write_text(previous)
        namespace = {'Path': Path, 'json': json, 're': re, 'shlex': shlex, 'tomllib': tomllib,
                     'GREETD_CFG': path, 'WAYLAND_SESSION': Path('/usr/local/bin/wayland-session')}
        tree = ast.parse(SCRIPT.read_text())
        functions = [node for node in tree.body if isinstance(node, ast.FunctionDef)
                     and node.name in ('is_custom_greeter', 'greetd_content')]
        exec(compile(ast.Module(body=functions, type_ignores=[]), str(SCRIPT), 'exec'), namespace)
        return namespace['greetd_content']('fixture-user', mode, force_tuigreet=force_tuigreet)

    def test_password_login_emits_the_bare_keys_consumed_by_greetd(self):
        with tempfile.TemporaryDirectory() as directory:
            content = self.render(directory)
            parsed = tomllib.loads(content)
            self.assertEqual(parsed['default_session']['user'], 'greeter')
            self.assertNotIn('initial_session', parsed)
            self.assertIn('\ncommand = "tuigreet ', content)
            self.assertNotRegex(content, r'(?m)^"[^"\n]+"\s*=')

    def test_explicit_autologin_and_luks_keep_the_requested_account(self):
        for mode in ('autologin', 'luks'):
            with self.subTest(mode=mode), tempfile.TemporaryDirectory() as directory:
                parsed = tomllib.loads(self.render(directory, mode))
                self.assertEqual(parsed['initial_session'],
                                 {'command': '/usr/local/bin/wayland-session', 'user': 'fixture-user'})

    def test_existing_terminal_and_general_values_are_preserved(self):
        previous = ('[terminal]\nvt=9\nswitch=false\n[general]\n'
                    'source_profile=false\nrunfile="/run/custom-greetd"\n')
        with tempfile.TemporaryDirectory() as directory:
            parsed = tomllib.loads(self.render(directory, previous=previous))
            self.assertEqual(parsed['terminal'], {'vt': 1, 'switch': False})
            self.assertEqual(parsed['general'], {'source_profile': False, 'runfile': '/run/custom-greetd'})

    def test_setting_names_outside_greetds_bare_key_syntax_are_rejected(self):
        with tempfile.TemporaryDirectory() as directory:
            with self.assertRaises(ValueError):
                self.render(directory, previous='[general]\n"unsupported key"=true\n')

    def test_custom_greeter_default_session_is_preserved(self):
        previous = (
            '[default_session]\n'
            'command = "sysc-greet --theme dark"\n'
            'user = "custom-greeter"\n'
            'extra_flag = true\n'
        )
        with tempfile.TemporaryDirectory() as directory:
            parsed = tomllib.loads(self.render(directory, previous=previous))
            self.assertEqual(parsed['default_session'], {
                'command': 'sysc-greet --theme dark',
                'user': 'custom-greeter',
                'extra_flag': True,
            })
            self.assertNotIn('initial_session', parsed)

    def test_custom_greeter_is_preserved_alongside_initial_session(self):
        previous = '[default_session]\ncommand = "cage -s -- regreet"\nuser = "greeter"\n'
        for mode in ('autologin', 'luks'):
            with self.subTest(mode=mode), tempfile.TemporaryDirectory() as directory:
                parsed = tomllib.loads(self.render(directory, mode, previous=previous))
                self.assertEqual(parsed['default_session'],
                                 {'command': 'cage -s -- regreet', 'user': 'greeter'})
                self.assertEqual(parsed['initial_session'],
                                 {'command': '/usr/local/bin/wayland-session', 'user': 'fixture-user'})

    def test_force_tuigreet_replaces_custom_and_malformed_default_sessions(self):
        cases = (
            '[default_session]\ncommand = "sysc-greet"\nuser = "greeter"\n',
            'default_session = "broken"\n',
            '[default_session]\ncommand = "sysc-greet"\n',
        )
        for previous in cases:
            with self.subTest(previous=previous), tempfile.TemporaryDirectory() as directory:
                parsed = tomllib.loads(self.render(directory, previous=previous, force_tuigreet=True))
                self.assertEqual(parsed['default_session']['user'], 'greeter')
                self.assertTrue(parsed['default_session']['command'].startswith('tuigreet '))

    def test_stock_placeholders_and_tuigreet_are_replaced_with_managed_tuigreet(self):
        cases = (
            '[default_session]\nuser = "greeter"\n',
            '[default_session]\ncommand = ""\nuser = "greeter"\n',
            '[default_session]\ncommand = "agreety --cmd /bin/sh"\nuser = "greeter"\n',
            '[default_session]\ncommand = "/usr/bin/tuigreet --time"\nuser = "greeter"\n',
        )
        for previous in cases:
            with self.subTest(previous=previous), tempfile.TemporaryDirectory() as directory:
                parsed = tomllib.loads(self.render(directory, previous=previous))
                self.assertEqual(
                    parsed['default_session'],
                    {
                        'command': 'tuigreet --time --remember --remember-session --cmd /usr/local/bin/wayland-session',
                        'user': 'greeter',
                    },
                )

    def test_invalid_existing_default_session_is_rejected(self):
        cases = (
            'default_session = "not-a-table"\n',
            '[default_session]\ncommand = 123\nuser = "greeter"\n',
            '[default_session]\ncommand = "sysc-greet"\n',
            '[default_session]\ncommand = "sysc-greet"\nuser = "   "\n',
            '[default_session]\ncommand = "sysc-greet"\nuser = 42\n',
            '[default_session]\ncommand = "sysc-greet"\nuser = "greeter"\n"bad key" = true\n',
            '[default_session]\ncommand = "sysc-greet"\nuser = "greeter"\nextra = ["a"]\n',
        )
        for previous in cases:
            with self.subTest(previous=previous), tempfile.TemporaryDirectory() as directory:
                with self.assertRaises(ValueError):
                    self.render(directory, previous=previous)

    def test_wayland_launcher_routes_output_to_the_journal_and_preserves_failure(self):
        tree = ast.parse(SCRIPT.read_text())
        assignment = next(node for node in tree.body if isinstance(node, ast.Assign)
                          and any(isinstance(target, ast.Name) and target.id == 'SESSION_CONTENT'
                                  for target in node.targets))
        launcher = ast.literal_eval(assignment.value)
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            for name in ('systemd-cat', 'start-hyprland'):
                command = root / name
                command.write_text('#!/bin/sh\nprintf "%s\\n" "$0" "$@" > "$FIXTURE_LOG"\nexit "$FIXTURE_RC"\n')
                command.chmod(0o755)
            for status in (0, 7):
                environment = os.environ | {'PATH': directory + ':' + os.environ['PATH'],
                                            'FIXTURE_LOG': str(root / 'calls'), 'FIXTURE_RC': str(status)}
                result = subprocess.run(['bash', '-c', launcher], env=environment, capture_output=True)
                self.assertEqual(result.returncode, status)
                arguments = (root / 'calls').read_text().splitlines()
                self.assertEqual(Path(arguments[0]).name, 'systemd-cat')
                self.assertEqual(arguments[1:], ['--identifier=hyprland-session',
                                                 '--stderr-priority=err', 'start-hyprland'])



class DisplayManagerDetection(unittest.TestCase):
    def detect(self):
        tree = ast.parse(SCRIPT.read_text())
        function = next(node for node in tree.body if isinstance(node, ast.FunctionDef)
                        and node.name == 'other_display_manager')
        namespace = {'os': os, 'Path': Path}
        exec(compile(ast.Module(body=[function], type_ignores=[]), str(SCRIPT), 'exec'), namespace)
        return namespace['other_display_manager']

    def test_only_a_live_non_greetd_alias_is_kept(self):
        detect = self.detect()
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            alias = root / 'display-manager.service'
            self.assertIsNone(detect(alias))  # fresh install: no alias
            for unit, expected in (('greetd.service', None), ('sddm.service', 'sddm.service')):
                (root / unit).write_text('[Unit]\n')
                alias.unlink(missing_ok=True)
                alias.symlink_to(root / unit)
                self.assertEqual(detect(alias), expected)
            alias.unlink()
            alias.symlink_to(root / 'lightdm.service')  # uninstalled display manager
            self.assertIsNone(detect(alias))


class GreeterDetection(unittest.TestCase):
    def classify(self):
        tree = ast.parse(SCRIPT.read_text())
        function = next(node for node in tree.body if isinstance(node, ast.FunctionDef)
                        and node.name == 'is_custom_greeter')
        namespace = {'Path': Path, 'shlex': shlex}
        exec(compile(ast.Module(body=[function], type_ignores=[]), str(SCRIPT), 'exec'), namespace)
        return namespace['is_custom_greeter']

    def test_managed_and_placeholder_commands_are_not_custom(self):
        is_custom = self.classify()
        for command in (
            '',
            '   \t  ',
            '""',
            '"   "',
            'tuigreet --time --cmd /usr/local/bin/wayland-session',
            '/usr/bin/tuigreet --time',
            'agreety --cmd /bin/sh',
            '/usr/bin/agreety   --cmd   /bin/sh',
            'agreety -c /bin/sh',
            'agreety --cmd=/bin/sh',
            'agreety --cmd /usr/bin/sh',
            'agreety -c /usr/bin/sh',
            'agreety --cmd=/usr/bin/sh',
        ):
            with self.subTest(command=command):
                self.assertFalse(is_custom(command))

    def test_alternative_wrapped_and_unparseable_commands_are_custom(self):
        is_custom = self.classify()
        for command in (
            'sysc-greet',
            'cage -s -- regreet',
            '/usr/bin/gtkgreet -l',
            'agreety --cmd /usr/local/bin/wayland-session',
            'env GTK_THEME=Adwaita tuigreet --time',
            'dbus-run-session tuigreet --time',
            'my-tuigreet-wrapper --time',
            'sysc-greet --note tuigreet',
            'sysc-greet --title "unterminated',
        ):
            with self.subTest(command=command):
                self.assertTrue(is_custom(command))


if __name__ == '__main__':
    unittest.main()
