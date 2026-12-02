"""Tests for temp_python_315_installer detection, redirect hook, and lifecycle helpers."""
import importlib.metadata
import importlib.util
import json
import subprocess
import tempfile
import unittest
from pathlib import Path
from types import ModuleType, SimpleNamespace
from unittest.mock import patch

path = Path(__file__).resolve().parents[1] / "temp_python_315_installer.py"
spec = importlib.util.spec_from_file_location("dusky_python_installer", path)
installer = importlib.util.module_from_spec(spec)
spec.loader.exec_module(installer)


def load_redirect_module() -> ModuleType:
    mod = ModuleType("_dusky_distro_redirect")
    exec(installer.REDIRECT_MOD_CONTENT, mod.__dict__)
    return mod


class ExistingRuntimeTests(unittest.TestCase):
    def check_version(self, version, accepted):
        args = SimpleNamespace(reinstall=False, force=False, no_default=False, tarball=None)
        calls = []

        def probe(_path, code):
            calls.append(code)
            if 'version_info[:3]' in code:
                return version
            if 'version_info[:2]' in code:
                return '3 14 final'
            return 'ok'

        with (patch.object(installer.platform, 'freedesktop_os_release', return_value={'ID': 'arch'}),
              patch.object(installer.shutil, 'which', return_value='/usr/bin/python3'),
              patch.object(installer, 'run_python', side_effect=probe),
              patch.object(installer, 'read_marker', return_value=None),
              patch.object(installer.tempfile, 'TemporaryDirectory', side_effect=RuntimeError('continue installation'))):
            if accepted:
                self.assertEqual(installer.cmd_install(args), 0)
                self.assertIn(installer.DESKTOP_PROBE, calls)
                self.assertIn(installer.UPDATER_PROBE, calls)
                self.assertIn(installer.RUNTIME_EXTRAS_PROBE, calls)
            else:
                # The older selected interpreter must not be reported as ready.
                # Stop before any archive download or filesystem changes.
                with self.assertRaisesRegex(RuntimeError, 'continue installation'):
                    installer.cmd_install(args)
                self.assertNotIn(installer.DESKTOP_PROBE, calls)

    def test_rc3_and_newer_are_preserved(self):
        for version in ('3 15 0 candidate 3', '3 15 0 final 0', '3 15 1 final 0', '3 16 0 final 0'):
            with self.subTest(version=version):
                self.check_version(version, True)

    def test_older_interpreters_do_not_satisfy_floor(self):
        for version in ('3 14 8 final 0', '3 15 0 alpha 7', '3 15 0 candidate 2'):
            with self.subTest(version=version):
                self.check_version(version, False)

    def test_selected_runtime_missing_dependencies_does_not_install_over_it(self):
        args = SimpleNamespace(reinstall=False, force=False, no_default=False, tarball=None)
        with (patch.object(installer.platform, 'freedesktop_os_release', return_value={'ID': 'arch'}),
              patch.object(installer.shutil, 'which', return_value='/usr/bin/python3'),
              patch.object(installer, 'run_python', side_effect=['3 15 1 final 0', RuntimeError('missing')]),
              patch.object(installer, 'read_marker', return_value=None) as marker):
            with self.assertRaisesRegex(RuntimeError, 'missing'):
                installer.cmd_install(args)
            marker.assert_called_once()

    def test_broken_selected_python_falls_through_to_managed_install(self):
        args = SimpleNamespace(reinstall=False, force=False, no_default=False, tarball=None)
        for error in (OSError('bad binary'), subprocess.CalledProcessError(1, ['python3'])):
            with self.subTest(error=type(error).__name__):
                with (patch.object(installer.platform, 'freedesktop_os_release', return_value={'ID': 'arch'}),
                      patch.object(installer.shutil, 'which', return_value='/usr/local/bin/python3'),
                      patch.object(installer, 'run_python', side_effect=[error, '3 14 final']),
                      patch.object(installer, 'read_marker', return_value=None),
                      patch.object(installer.tempfile, 'TemporaryDirectory', side_effect=RuntimeError('proceed'))):
                    with self.assertRaisesRegex(RuntimeError, 'proceed'):
                        installer.cmd_install(args)

    def test_older_managed_runtime_is_upgraded(self):
        args = SimpleNamespace(reinstall=False, force=False, no_default=False, tarball=None)
        marker = {'version': '3.15.0rc3', 'arch': installer.ARCH_TAG, 'files': []}
        with (patch.object(installer.platform, 'freedesktop_os_release', return_value={'ID': 'arch'}),
              patch.object(installer, 'read_marker', return_value=marker),
              patch.object(installer, 'run_python', return_value='3 14 final'),
              patch.object(installer.tempfile, 'TemporaryDirectory', side_effect=RuntimeError('upgrade'))):
            with self.assertRaisesRegex(RuntimeError, 'upgrade'):
                installer.cmd_install(args)

    def test_newer_managed_runtime_is_not_downgraded(self):
        args = SimpleNamespace(reinstall=False, force=False, no_default=False, tarball=None)
        marker = {'version': '3.15.99', 'arch': installer.ARCH_TAG, 'files': []}
        with (patch.object(installer.platform, 'freedesktop_os_release', return_value={'ID': 'arch'}),
              patch.object(installer, 'read_marker', return_value=marker)):
            with self.assertRaisesRegex(RuntimeError, 'newer'):
                installer.cmd_install(args)


class DistroRedirectHookTests(unittest.TestCase):
    def run_redirect(self, *, orig_argv, argv, realpath_map, prefix='/usr/local',
                     base_prefix='/usr/local', executable='/usr/local/bin/python3.15',
                     system_python='/usr/bin/python3', system_ok=True):
        mod = load_redirect_module()
        exec_calls = []

        def fake_realpath(p):
            return realpath_map.get(p, p)

        with (patch.object(mod.sys, 'orig_argv', orig_argv),
              patch.object(mod.sys, 'argv', argv),
              patch.object(mod.sys, 'prefix', prefix),
              patch.object(mod.sys, 'base_prefix', base_prefix),
              patch.object(mod.sys, 'executable', executable),
              patch.object(mod.os.path, 'realpath', side_effect=fake_realpath),
              patch.object(mod.os.path, 'isfile', return_value=system_ok),
              patch.object(mod.os, 'access', return_value=system_ok),
              patch.object(mod.os, 'execv', side_effect=lambda exe, av: exec_calls.append((exe, av)))):
            mod.maybe_redirect(system_python)
        return exec_calls

    def test_usr_bin_script_via_python3_redirects_preserving_flags_and_args(self):
        calls = self.run_redirect(
            orig_argv=['python3', '-u', '-B', '/usr/bin/lutris', '--debug', 'game'],
            argv=['/usr/bin/lutris', '--debug', 'game'],
            realpath_map={
                '/usr/bin/lutris': '/usr/bin/lutris',
                '/usr/local/bin/python3.15': '/usr/local/bin/python3.15',
                '/usr/bin/python3': '/usr/bin/python3.14',
            },
        )
        self.assertEqual(
            calls,
            [('/usr/bin/python3', ['/usr/bin/python3', '-u', '-B', '/usr/bin/lutris', '--debug', 'game'])],
        )

    def test_symlink_to_usr_share_redirects(self):
        calls = self.run_redirect(
            orig_argv=['/usr/local/bin/python3', '/usr/bin/hp-setup', '-i'],
            argv=['/usr/bin/hp-setup', '-i'],
            realpath_map={
                '/usr/bin/hp-setup': '/usr/share/hplip/setup.py',
                '/usr/local/bin/python3.15': '/usr/local/bin/python3.15',
                '/usr/bin/python3': '/usr/bin/python3.14',
            },
        )
        self.assertEqual(
            calls,
            [('/usr/bin/python3', ['/usr/bin/python3', '/usr/bin/hp-setup', '-i'])],
        )

    def test_explicit_python315_does_not_redirect(self):
        calls = self.run_redirect(
            orig_argv=['/usr/local/bin/python3.15', '/usr/bin/lutris'],
            argv=['/usr/bin/lutris'],
            realpath_map={
                '/usr/bin/lutris': '/usr/bin/lutris',
                '/usr/local/bin/python3.15': '/usr/local/bin/python3.15',
                '/usr/bin/python3': '/usr/bin/python3.14',
            },
        )
        self.assertEqual(calls, [])

    def test_home_and_usr_local_scripts_do_not_redirect(self):
        for script in ('/home/dusk/user_scripts/dusky.py', '/usr/local/bin/mytool', '/usr/local/lib/tool.py'):
            with self.subTest(script=script):
                calls = self.run_redirect(
                    orig_argv=['python3', script],
                    argv=[script],
                    realpath_map={
                        script: script,
                        '/usr/local/bin/python3.15': '/usr/local/bin/python3.15',
                        '/usr/bin/python3': '/usr/bin/python3.14',
                    },
                )
                self.assertEqual(calls, [])

    def test_special_invocations_do_not_redirect(self):
        for arg0 in ('', '-c', '-m', '-'):
            with self.subTest(arg0=arg0):
                calls = self.run_redirect(
                    orig_argv=['python3', arg0],
                    argv=[arg0],
                    realpath_map={
                        '/usr/local/bin/python3.15': '/usr/local/bin/python3.15',
                        '/usr/bin/python3': '/usr/bin/python3.14',
                    },
                )
                self.assertEqual(calls, [])

    def test_venv_with_system_site_packages_does_not_redirect(self):
        calls = self.run_redirect(
            orig_argv=['/home/dusk/venv/bin/python3', '/usr/bin/lutris'],
            argv=['/usr/bin/lutris'],
            prefix='/home/dusk/venv',
            base_prefix='/usr/local',
            realpath_map={
                '/usr/bin/lutris': '/usr/bin/lutris',
                '/usr/local/bin/python3.15': '/usr/local/bin/python3.15',
                '/usr/bin/python3': '/usr/bin/python3.14',
            },
        )
        self.assertEqual(calls, [])

    def test_loop_guard_blocks_exec_when_system_python_matches_executable(self):
        calls = self.run_redirect(
            orig_argv=['python3', '/usr/bin/lutris'],
            argv=['/usr/bin/lutris'],
            realpath_map={
                '/usr/bin/lutris': '/usr/bin/lutris',
                '/usr/local/bin/python3.15': '/usr/local/bin/python3.15',
                '/usr/bin/python3': '/usr/local/bin/python3.15',
            },
        )
        self.assertEqual(calls, [])

    def test_pth_line_is_valid_single_line_import(self):
        self.assertTrue(installer.REDIRECT_PTH_CONTENT.startswith('import '))
        self.assertEqual(len(installer.REDIRECT_PTH_CONTENT.splitlines()), 1)
        compile(installer.REDIRECT_PTH_CONTENT, '<pth>', 'exec')


class LifecycleAndHelperTests(unittest.TestCase):
    def test_parse_version_orders_prereleases_before_finals(self):
        self.assertLess(installer.parse_version('3.15.0rc3'), installer.parse_version('3.15.0'))
        self.assertLess(installer.parse_version('3.15.2rc1'), installer.parse_version('3.15.2'))
        self.assertLess(installer.parse_version('3.15.2'), installer.parse_version('3.15.3rc1'))
        with self.assertRaises(RuntimeError):
            installer.parse_version('not-a-version')

    def test_updater_probe_handles_prerelease_and_postrelease_versions(self):
        fake_rich = ModuleType('rich')
        fake_textual = ModuleType('textual')
        for ver, should_pass in (
            ('8.2.8', True),
            ('8.3.0rc1', True),
            ('8.3.0.post1', True),
            ('9.0', True),
            ('8.2.7', False),
            ('8.2.7.post1', False),
        ):
            with self.subTest(version=ver):
                with (patch.dict('sys.modules', {'rich': fake_rich, 'textual': fake_textual}),
                      patch.object(importlib.metadata, 'version', return_value=ver)):
                    if should_pass:
                        exec(installer.UPDATER_PROBE, {})
                    else:
                        with self.assertRaises(AssertionError):
                            exec(installer.UPDATER_PROBE, {})

    def test_fast_path_syncs_redirect_hook_and_tarball_bypasses_fast_path(self):
        with tempfile.TemporaryDirectory() as tmp:
            prefix = Path(tmp)
            marker_path = prefix / 'lib/dusky-python.json'
            want_bin = prefix / f'bin/python{installer.PY_XY}'
            want_bin.parent.mkdir(parents=True, exist_ok=True)
            want_bin.write_text('#!/bin/sh\n', encoding='utf-8')
            marker_data = {
                'version': installer.VERSION,
                'arch': installer.ARCH_TAG,
                'files': [f'bin/python{installer.PY_XY}'],
                'shadow': {'links': [], 'backed_up': {}},
            }
            marker_path.parent.mkdir(parents=True, exist_ok=True)
            marker_path.write_text(json.dumps(marker_data), encoding='utf-8')

            with (patch.object(installer, 'PREFIX', prefix),
                  patch.object(installer, 'MARKER', marker_path),
                  patch.object(installer, 'WANT_BIN', want_bin),
                  patch.object(installer.platform, 'freedesktop_os_release', return_value={'ID': 'arch'}),
                  patch.object(installer, 'run_python', return_value='3 14 final'),
                  patch.object(installer, 'verify_runtime'),
                  patch.object(installer, 'check_path')):
                args = SimpleNamespace(
                    reinstall=False, force=False, no_default=False,
                    tarball=None, caller_path='/usr/local/bin:/usr/bin',
                )
                self.assertEqual(installer.cmd_install(args), 0)
                for rel, content in installer.REDIRECT_FILES.items():
                    hook_file = prefix / rel
                    self.assertTrue(hook_file.is_file())
                    self.assertEqual(hook_file.read_text(encoding='utf-8'), content)
                    self.assertEqual(hook_file.stat().st_mode & 0o777, 0o644)
                saved_marker = json.loads(marker_path.read_text(encoding='utf-8'))
                self.assertIn(installer.REDIRECT_PTH_REL, saved_marker['files'])
                self.assertIn(installer.REDIRECT_MOD_REL, saved_marker['files'])

                # Supplying --tarball must bypass the same-version fast-path.
                args_tarball = SimpleNamespace(
                    reinstall=False, force=False, no_default=False,
                    tarball='/tmp/custom.tar.gz', caller_path=None,
                )
                with patch.object(installer.tempfile, 'TemporaryDirectory', side_effect=RuntimeError('bypassed')):
                    with self.assertRaisesRegex(RuntimeError, 'bypassed'):
                        installer.cmd_install(args_tarball)

    def test_prune_managed_pycache_preserves_user_packages(self):
        with tempfile.TemporaryDirectory() as tmp:
            prefix = Path(tmp)
            site_dir = prefix / installer.REDIRECT_SITE_DIR
            cache_dir = site_dir / '__pycache__'
            cache_dir.mkdir(parents=True, exist_ok=True)
            managed_pyc = cache_dir / f'_dusky_distro_redirect.{installer.PYCACHE_TAG}.pyc'
            managed_opt_pyc = cache_dir / f'_dusky_distro_redirect.{installer.PYCACHE_TAG}.opt-1.pyc'
            user_pyc = cache_dir / f'user_pkg.{installer.PYCACHE_TAG}.pyc'
            managed_pyc.write_bytes(b'x')
            managed_opt_pyc.write_bytes(b'x')
            user_pyc.write_bytes(b'y')

            with patch.object(installer, 'PREFIX', prefix):
                installer.prune_managed_pycache([installer.REDIRECT_MOD_REL])
                self.assertFalse(managed_pyc.exists())
                self.assertFalse(managed_opt_pyc.exists())
                self.assertTrue(user_pyc.exists())

                # Removing the remaining user file lets empty __pycache__ prune cleanly.
                user_pyc.unlink()
                managed_pyc.write_bytes(b'x')
                installer.prune_managed_pycache([installer.REDIRECT_MOD_REL])
                self.assertFalse(cache_dir.exists())


if __name__ == '__main__':
    unittest.main()
