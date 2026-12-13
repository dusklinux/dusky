"""Focused regressions and protocol checks using disposable files and processes."""
import array
from contextlib import redirect_stdout
import dataclasses
import importlib.util
import io
import json
import os
from pathlib import Path
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

SOURCE = Path(os.environ.get('RUNNER_AUDIT_SOURCE') or
              Path(__file__).resolve().parents[1] / 'master_runner.py')
spec = importlib.util.spec_from_file_location('runner_audit_target', SOURCE)
r = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = r
spec.loader.exec_module(r)
r.Log.level = r.Verbosity.QUIET


class AuditTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix='runner-audit-')
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        (self.root / 'profiles').mkdir()
        (self.root / 'profiles/game.toml').write_text(
            '[paths]\ngame_dir = ' + json.dumps(str(self.root)) + '\n', encoding='utf-8')
        self.mgr = r.ProfileManager(self.root)

    def load_config(self, text):
        (self.root / 'config.toml').write_text(text, encoding='utf-8')
        return r.ProfileManager(self.root).load('game')

    def test_invalid_section_shapes_are_configuration_errors(self):
        for config in ('runtime = 7', 'runtime = "wine"', 'runtime = [1]',
                       '[runtime]\nwine = 7', '[graphics]\ngamescope = false'):
            with self.subTest(config=config), self.assertRaises(r.ConfigError):
                self.load_config(config)

    def test_array_override_preserves_quoted_values(self):
        self.assertEqual(r.coerce_scalar('["a,b", "true", "12", "a b", "λ"]'),
                         ['a,b', 'true', '12', 'a b', 'λ'])

    def test_invalid_array_override_is_configuration_error(self):
        with self.assertRaises(r.ConfigError):
            r.coerce_scalar('["unterminated]')

    def test_array_elements_are_validated(self):
        for text in ('[hooks]\npre_launch = [7]',
                     '[runtime.wine]\nwinetricks = [false]',
                     '[runtime.wine]\nredistributables = [{}]',
                     '[graphics.gamescope]\nextra_args = [1]'):
            with self.subTest(config=text), self.assertRaises(r.ConfigError):
                self.load_config(text)

    def test_numeric_domains_are_validated(self):
        for text in ('[audio]\nrate = -1', '[audio]\nquantum = -2',
                     '[graphics.gamescope]\nwidth = -1',
                     '[storage]\ndwarfs_workers = -1',
                     '[graphics]\nshader_cache_size_gb = -1'):
            with self.subTest(config=text), self.assertRaises(r.ConfigError):
                self.load_config(text)

    def test_empty_command_has_nonthrowing_error_result(self):
        self.assertEqual(r.run_cmd([]).rc, 127)

    def test_helper_uses_supplied_path(self):
        command = self.root / 'audit-helper'
        command.write_text('#!/bin/sh\nprintf correct-path', encoding='utf-8')
        command.chmod(0o700)
        result = r.run_cmd(['audit-helper'], env=dict(os.environ, PATH=str(self.root)))
        self.assertEqual(result.rc, 0, result.err)
        self.assertEqual(result.out, 'correct-path')

    def test_zero_available_memory_is_preserved(self):
        with patch.object(r, 'read_text', return_value='MemTotal: 16384 kB\nMemAvailable: 0 kB\n'):
            self.assertEqual(r.MemInfo.read().available_kib, 0)

    def test_gpu_selector_is_case_and_whitespace_insensitive(self):
        intel = r.Gpu('card0', '', '', '0000:00:02.0', 0x8086, 1, '', 'i915', True, '', 'Intel')
        nvidia = r.Gpu('card1', '', '', '0000:01:00.0', 0x10DE, 2, '', 'nvidia', False, '', 'NVIDIA')
        with patch.object(r, 'gpus', return_value=(intel, nvidia)):
            self.assertIs(r.select_gpu(' INTEGRATED '), intel)

    def test_prefix_architecture_mismatch_is_rejected_before_changes(self):
        prefix = r.WinePrefix(self.root / 'prefix', arch='win64')
        prefix.path.mkdir()
        (prefix.path / 'system.reg').write_text('WINE REGISTRY Version 2\n\n#arch=win32\n', encoding='utf-8')
        (prefix.path / 'user.reg').write_text('ready', encoding='utf-8')
        with patch.object(r, 'run_cmd') as execute, self.assertRaises(r.ConfigError):
            prefix.provision(root_dir=self.root, redistributables=[], winetricks=[])
        execute.assert_not_called()

    def translator_fixture(self):
        source = self.root / 'data/lutris/runtime/dxvk/2.9/x64'
        source.mkdir(parents=True)
        (source / 'd3d11.dll').write_bytes(b'translator')
        prefix = r.WinePrefix(self.root / 'prefix')
        system = prefix.drive_c / 'windows/system32'
        system.mkdir(parents=True)
        dll = system / 'd3d11.dll'
        dll.write_bytes(b'original')
        return prefix, source, dll

    def test_disabling_removed_translator_restores_original(self):
        prefix, source, dll = self.translator_fixture()
        with patch.object(r, 'XDG_DATA_HOME', self.root / 'data'):
            prefix.link_translators(want_vkd3d=False)
            dll.unlink()  # Upgrade repair may already have removed a dangling link.
            prefix.link_translators(want_dxvk=False, want_vkd3d=False)
        self.assertEqual(dll.read_bytes(), b'original')

    def test_failed_dll_publish_restores_original(self):
        prefix, source, dll = self.translator_fixture()
        with patch.object(r, 'XDG_DATA_HOME', self.root / 'data'), \
             patch.object(Path, 'symlink_to', side_effect=OSError('injected link failure')):
            with self.assertRaises(OSError):
                prefix.link_translators(want_vkd3d=False)
        self.assertEqual(dll.read_bytes(), b'original')

    def test_missing_translator_does_not_silently_succeed(self):
        prefix, source, dll = self.translator_fixture()
        (source / 'd3d11.dll').unlink()
        with patch.object(r, 'XDG_DATA_HOME', self.root / 'data'), \
             patch.object(r.Path, 'is_dir', autospec=True, side_effect=lambda p: p == dll.parent or p == source), \
             self.assertRaises(r.ConfigError):
            prefix.link_translators(want_vkd3d=False)

    def test_toml_serialization_handles_control_characters(self):
        value = ''.join(map(chr, range(32))) + '\x7fline\nbreak\t"slash\\λ'
        self.assertEqual(r.tomllib.loads('name = "' + r._toml_str(value) + '"')['name'], value)

    def test_winetricks_uses_the_selected_wine_build(self):
        prefix = r.WinePrefix(self.root / 'prefix', wine_bin='/custom/build/bin/wine')
        with patch.object(r, 'have', return_value=True), \
             patch.object(r, 'run_cmd', return_value=r.Ran(0, '', '')) as execute:
            prefix._run_winetricks({}, self.root, ['vcrun2022'])
        argv = execute.call_args_list[0].args[0]
        env = execute.call_args_list[0].kwargs['env']
        self.assertEqual(argv, ['winetricks', '--unattended', 'vcrun2022'])
        self.assertEqual(env['WINE'], '/custom/build/bin/wine')
        self.assertEqual(env['WINESERVER'], prefix.server_bin)

    def test_provisioning_order_changes_invalidate_stamp(self):
        for field in ('redistributables', 'winetricks'):
            with self.subTest(field=field):
                prefix = r.WinePrefix(self.root / field)
                prefix.path.mkdir()
                for name in ('system.reg', 'user.reg'):
                    (prefix.path / name).write_text('ready', encoding='utf-8')
                arguments = dict(root_dir=self.root, redistributables=[], winetricks=[])
                arguments[field] = ['second', 'first']
                with patch.object(r, 'RUNTIME_DIR', self.root / 'runtime'), \
                     patch.object(r.WinePrefix, 'prune_broken_symlinks'), \
                     patch.object(r.WinePrefix, 'unify_user_dirs'), \
                     patch.object(r.WinePrefix, 'suppress_crash_dialogs'), \
                     patch.object(r.WinePrefix, 'clean_stale_crash_markers'), \
                     patch.object(r.WinePrefix, 'link_translators'), \
                     patch.object(r.WinePrefix, 'serverwait'), \
                     patch.object(r.WinePrefix, '_install_redists') as redists, \
                     patch.object(r.WinePrefix, '_run_winetricks') as tricks:
                    prefix.provision(**arguments)
                    prefix.provision(**arguments)
                    self.assertEqual((redists if field == 'redistributables' else tricks).call_count, 1)
                    arguments[field].reverse()
                    prefix.provision(**arguments)
                    self.assertEqual((redists if field == 'redistributables' else tricks).call_count, 2)

    def test_proton_runtime_storage_is_independent_of_game_home(self):
        profile = self.mgr.load('game', overrides={
            'runtime': {'type': 'umu'}, 'env': {'HOME': str(self.root / 'game-home')}})
        builder = r.EnvironmentBuilder(profile, r.resolve_paths(profile), dry_run=True)
        builder.stage_profile_env()
        with patch.object(r, 'have', return_value=True):
            builder.stage_wine(under_gamescope=False)
        self.assertEqual(builder.env['UMU_FOLDERS_PATH'], str(r.XDG_DATA_HOME))

    def test_umu_rejects_silently_ignored_provisioning(self):
        with self.assertRaises(r.ConfigError):
            self.mgr.load('game', overrides={'runtime': {'type': 'umu', 'wine': {'winetricks': ['vcrun2022']}}})

    def test_wayland_backends_are_consistent_inside_gamescope(self):
        profile = self.mgr.load('game', overrides={'runtime': {'type': 'wine'}})
        builder = r.EnvironmentBuilder(profile, r.resolve_paths(profile), dry_run=True)
        builder.stage_session(under_gamescope=True)
        self.assertNotIn('DISPLAY', builder.env)
        for variable in ('SDL_VIDEODRIVER', 'GDK_BACKEND', 'QT_QPA_PLATFORM'):
            self.assertEqual(builder.env[variable], 'wayland')
        self.assertEqual(builder.env['PROTON_ENABLE_WAYLAND'], '1')

    def test_automatic_gamescope_gpu_uses_primary_consistently(self):
        intel = r.Gpu('card0', '', '', '0000:00:02.0', 0x8086, 1, '', 'i915', True, '', 'Intel')
        nvidia = r.Gpu('card1', '', '', '0000:01:00.0', 0x10DE, 2, '', 'nvidia', False, '', 'NVIDIA')
        profile = self.mgr.load('game')
        paths = r.resolve_paths(profile)
        with patch.object(r, 'gpus', return_value=(intel, nvidia)), \
             patch.object(r, 'vulkan_icds', return_value=()):
            builder = r.EnvironmentBuilder(profile, paths, dry_run=True)
            builder.stage_gpu(under_gamescope=True)
            self.assertIs(builder.gpu, intel)
            argv = r.PipelineBuilder(profile, paths, []).gamescope_argv()
            self.assertEqual(argv[argv.index('--prefer-vk-device') + 1], intel.vk_device_select)

    def test_explicit_gamescope_gpu_choice_is_preserved(self):
        intel = r.Gpu('card0', '', '', '0000:00:02.0', 0x8086, 1, '', 'i915', True, '', 'Intel')
        nvidia = r.Gpu('card1', '', '', '0000:01:00.0', 0x10DE, 2, '', 'nvidia', False, '', 'NVIDIA')
        with patch.object(r, 'gpus', return_value=(intel, nvidia)), \
             patch.object(r, 'vulkan_icds', return_value=()):
            for mode in ('nvidia', 'discrete', '0000:01:00.0'):
                with self.subTest(mode=mode):
                    profile = self.mgr.load('game', overrides={'graphics': {'gpu': mode}})
                    paths = r.resolve_paths(profile)
                    builder = r.EnvironmentBuilder(profile, paths, dry_run=True)
                    builder.stage_gpu(under_gamescope=True)
                    self.assertIs(builder.gpu, nvidia)
                    argv = r.PipelineBuilder(profile, paths, []).gamescope_argv()
                    self.assertEqual(argv[argv.index('--prefer-vk-device') + 1], nvidia.vk_device_select)

    def test_automatic_direct_launch_still_prefers_discrete(self):
        intel = r.Gpu('card0', '', '', '0000:00:02.0', 0x8086, 1, '', 'i915', True, '', 'Intel')
        nvidia = r.Gpu('card1', '', '', '0000:01:00.0', 0x10DE, 2, '', 'nvidia', False, '', 'NVIDIA')
        profile = self.mgr.load('game')
        with patch.object(r, 'gpus', return_value=(intel, nvidia)), \
             patch.object(r, 'vulkan_icds', return_value=()):
            builder = r.EnvironmentBuilder(profile, r.resolve_paths(profile), dry_run=True)
            builder.stage_gpu(under_gamescope=False)
            self.assertIs(builder.gpu, nvidia)

    def test_gpus_does_not_invoke_vulkaninfo(self):
        with patch.object(r, 'run_cmd') as mock_cmd, \
             patch.object(r, '_enumerate_gpus_raw', return_value=()), \
             patch.object(r, '_pci_ids_db', return_value={}):
            r.gpus.cache_clear()
            _ = r.gpus()
            mock_cmd.assert_not_called()

    def test_stage_gpu_isolates_integrated_gpu_from_nvidia(self):
        intel = r.Gpu('card0', '', '', '0000:00:02.0', 0x8086, 1, '', 'i915', True, '', 'Intel')
        nvidia = r.Gpu('card1', '', '', '0000:01:00.0', 0x10DE, 2, '', 'nvidia', False, '', 'NVIDIA')
        profile = self.mgr.load('game', overrides={'graphics': {'gpu': 'integrated'}})
        with patch.object(r, 'gpus', return_value=(intel, nvidia)), \
             patch.object(r, 'vulkan_icds', return_value=()), \
             patch.object(r.EnvironmentBuilder, '_find_mesa_egl', return_value='/usr/share/glvnd/egl_vendor.d/50_mesa.json'), \
             patch.object(r.EnvironmentBuilder, '_find_vaapi_driver', return_value='iHD'):
            builder = r.EnvironmentBuilder(profile, r.resolve_paths(profile), dry_run=True)
            builder.stage_gpu(under_gamescope=False)
            self.assertIs(builder.gpu, intel)
            self.assertEqual(builder.env.get('__NV_PRIME_RENDER_OFFLOAD'), '0')
            self.assertNotIn('__GLX_VENDOR_LIBRARY_NAME', builder.env)
            self.assertNotIn('ANV_ENABLE_PIPELINE_CACHE', builder.env)
            self.assertEqual(builder.env.get('__EGL_VENDOR_LIBRARY_FILENAMES'), '/usr/share/glvnd/egl_vendor.d/50_mesa.json')
            self.assertEqual(builder.env.get('DISABLE_LAYER_NV_OPTIMUS_1'), '1')
            self.assertEqual(builder.env.get('DISABLE_LAYER_NV_PRESENT_1'), '1')
            self.assertEqual(builder.env.get('PROTON_HIDE_NVIDIA_GPU'), '1')
            self.assertEqual(builder.env.get('LIBVA_DRIVER_NAME'), 'iHD')
            self.assertNotIn('VDPAU_DRIVER', builder.env)

    def test_stage_wine_nvapi_gated_on_active_nvidia_gpu(self):
        intel = r.Gpu('card0', '', '', '0000:00:02.0', 0x8086, 1, '', 'i915', True, '', 'Intel')
        nvidia = r.Gpu('card1', '', '', '0000:01:00.0', 0x10DE, 2, '', 'nvidia', False, '', 'NVIDIA')
        profile = self.mgr.load('game', overrides={'runtime': {'type': 'wine', 'wine': {'dxvk_nvapi': True}}})
        with patch.object(r, 'gpus', return_value=(intel, nvidia)), \
             patch.object(r, 'vulkan_icds', return_value=()), \
             patch.object(r.WinePrefix, 'provision') as mock_prov, \
             patch.object(r.WinePrefix, 'set_graphics_driver'):
            builder = r.EnvironmentBuilder(profile, r.resolve_paths(profile), dry_run=True)
            builder.gpu = intel
            builder.env['WAYLAND_DISPLAY'] = 'wayland-1'
            builder.stage_wine(under_gamescope=False)
            self.assertNotIn('DXVK_ENABLE_NVAPI', builder.env)
            self.assertNotIn('DXVK_NVAPIHACK', builder.env)
            self.assertNotIn('nvapi', builder.env.get('WINEDLLOVERRIDES', ''))
            self.assertEqual(builder.env.get('PROTON_HIDE_NVIDIA_GPU'), '1')
            mock_prov.assert_not_called()
            self.assertFalse(builder.want_nvapi)
            self.assertFalse(builder.want_dlss)

    def test_case_insensitive_executable_resolution(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            target_dir = root / "Bin" / "X64"
            target_dir.mkdir(parents=True)
            target_file = target_dir / "Game.exe"
            target_file.touch()

            profile = self.mgr.load('game', overrides={'paths': {'executable': 'bin/x64/game.exe'}})
            paths = dataclasses.replace(r.resolve_paths(profile), game_dir=root)
            pipe = r.PipelineBuilder(profile, paths, dry_run=False, extra_args=[])
            resolved = pipe.resolve_executable()
            self.assertEqual(resolved, target_file)

    def test_wine_batch_script_invoked_via_cmd(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            script_file = root / "installer.bat"
            script_file.touch()

            profile = self.mgr.load('game', overrides={
                'runtime': {'type': 'wine'},
                'paths': {'executable': 'installer.bat', 'arguments': ['/silent']}
            })
            paths = dataclasses.replace(r.resolve_paths(profile), game_dir=root)
            pipe = r.PipelineBuilder(profile, paths, dry_run=True, extra_args=[])
            argv, _ = pipe.build(under_gamescope=False)
            self.assertEqual(argv[-5:], ["wine", "cmd", "/c", str(script_file), "/silent"])

    def test_wine_offline_skips_mono_and_gecko(self):
        profile = self.mgr.load('game', overrides={'runtime': {'type': 'wine'}})
        builder = r.EnvironmentBuilder(profile, r.resolve_paths(profile), dry_run=True)
        builder.env['WAYLAND_DISPLAY'] = 'wayland-1'
        builder.stage_wine(under_gamescope=False)
        self.assertEqual(builder.env.get('WINE_SKIP_GECKO_INSTALLATION'), '1')
        self.assertEqual(builder.env.get('WINE_SKIP_MONO_INSTALLATION'), '1')

    def test_no_scope_wait_is_event_driven(self):
        selector = r.selectors.DefaultSelector()
        original = selector.select
        timeouts = []
        def select(timeout=None):
            timeouts.append(timeout)
            return original(timeout)
        selector.select = select
        child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(.15)'],
                                 process_group=0)
        self.addCleanup(child.wait)
        with patch.object(r.selectors, 'DefaultSelector', return_value=selector):
            self.assertEqual(r.Supervisor(child).wait(), 0)
        self.assertEqual(timeouts, [None])

    def test_partial_translator_failure_keeps_completed_links_tracked(self):
        prefix, source, dll = self.translator_fixture()
        with patch.object(r, 'XDG_DATA_HOME', self.root / 'data'), \
             patch.object(r.Path, 'is_dir', autospec=True,
                          side_effect=lambda p: p in (source.parent.parent, source.parent,
                                                      source, dll.parent)), \
             self.assertRaises(r.ConfigError):
            prefix.link_translators(want_vkd3d=True)
        managed = json.loads((prefix.path / '.master-runner-dlls.json').read_text(encoding='utf-8'))
        self.assertEqual(managed[str(dll)], str((source / 'd3d11.dll').resolve()))

    def test_affinity_large_range_is_bounded_by_usable_cpus(self):
        with patch.object(r.os, 'sched_getaffinity', return_value={0, 3, 7}):
            self.assertEqual(r.parse_affinity('0-1000000000000'), [0, 3, 7])

    def test_removed_legacy_keys_and_predicates_are_rejected(self):
        for cfg in (
            '[graphics]\nprefer_xwayland = false\n',
            '[graphics]\nwayland_native = true\n',
            '[graphics.gamescope]\nexpose_wayland = true\n',
            '[storage]\nunion_backend = "fuse-overlayfs"\n',
            '[when.kwin.performance]\ngamemode = false\n',
            '[when.wayland.performance]\ngamemode = false\n',
            '[when.kernel_ge_7_1.performance]\ngamemode = false\n',
        ):
            with self.subTest(cfg=cfg), self.assertRaises(r.ConfigError):
                self.load_config(cfg)

    def test_bwrap_binds_and_pipeline_ordering(self):
        exe = self.root / 'game.x86_64'
        exe.write_text('#!/bin/sh\n', encoding='utf-8')
        exe.chmod(0o755)
        shim = self.root / 'runner_shim.so'
        shim.write_bytes(b'elf')
        prefix_dir = self.root / 'new_prefix'
        profile = self.mgr.load('game', overrides={
            'paths': {'executable': 'game.x86_64'},
            'runtime': {'type': 'wine', 'wine': {'prefix_dir': str(prefix_dir)}},
            'graphics': {'gamescope': {'enabled': True}},
            'performance': {'gamemode': True, 'cpu_affinity': '0'},
            'sandbox': {'enabled': True, 'isolate_home': True},
            'runner': {'use_systemd_scope': True},
        })
        paths = r.resolve_paths(profile)
        pipe = r.PipelineBuilder(profile, paths, [], dry_run=False)
        with patch.object(r, 'have', return_value=True), \
             patch.object(r, 'gpus', return_value=()), \
             patch.object(r.os, 'sched_getaffinity', return_value={0, 1}):
            argv, _ = pipe.build(under_gamescope=True, shim_path=shim)
        self.assertTrue(prefix_dir.is_dir())
        idx_scope = argv.index('systemd-run')
        idx_gm = argv.index('gamemoderun')
        idx_gs = argv.index('gamescope')
        idx_bw = argv.index('bwrap')
        idx_ts = argv.index('taskset')
        idx_wine = argv.index('wine')
        self.assertTrue(idx_scope < idx_gm < idx_gs < idx_bw < idx_ts < idx_wine)
        self.assertIn('/sys/devices', argv)
        self.assertIn('/sys/class/drm', argv)
        self.assertIn('/dev/input', argv)
        self.assertIn(str(shim), argv)
        self.assertIn(str(prefix_dir), argv)
        self.assertIn(str(r.XDG_RUNTIME_DIR), argv)
        self.assertNotIn('--new-session', argv)
        self.assertNotIn('--unshare-ipc', argv)

    def test_sandbox_rejected_for_umu_and_proton(self):
        for rt in ('umu', 'proton'):
            with self.subTest(rt=rt), self.assertRaises(r.ConfigError):
                self.mgr.load('game', overrides={
                    'runtime': {'type': rt},
                    'sandbox': {'enabled': True},
                })

    def test_vulkan_icd_radv_alias_and_cache_invalidation(self):
        amd = r.Gpu('card0', '', '', '0000:03:00.0', 0x1002, 0x744c, '', 'amdgpu', True, '', 'AMD')
        radv_icd = r.VulkanICD(Path('/usr/share/vulkan/icd.d/radeon_icd.x86_64.json'),
                               'libvulkan_radeon.so', '1.4.0', 'amd', False)
        profile = self.mgr.load('game', overrides={'graphics': {'gpu': 'amd', 'vulkan_icd': 'radv'}})
        with patch.object(r, 'gpus', return_value=(amd,)), \
             patch.object(r, 'vulkan_icds', return_value=(radv_icd,)):
            builder = r.EnvironmentBuilder(profile, r.resolve_paths(profile), dry_run=True)
            builder.stage_gpu(under_gamescope=False)
            self.assertEqual(builder.env.get('VK_DRIVER_FILES'), str(radv_icd.manifest))

        cache_file = self.root / 'vulkan_devices.json'
        cache_file.write_text(json.dumps({'1002:744c': ['Old Name', 'old-uuid', 'stale-stamp']}), encoding='utf-8')
        vk_out = 'GPU0:\n\tvendorID = 0x1002\n\tdeviceID = 0x744c\n\tdeviceName = New RADV\n\tdeviceUUID = aa-bb\n'
        with patch.object(r, 'VULKAN_DEVICE_CACHE', cache_file), \
             patch.object(r, '_gpu_driver_stamp', return_value='new-stamp'), \
             patch.object(r, 'have', return_value=True), \
             patch.object(r, 'vulkan_icds', return_value=(radv_icd,)), \
             patch.object(r, 'run_cmd', return_value=r.Ran(0, vk_out, '')) as mock_run:
            self.assertEqual(r.resolve_gpu_vulkan_info(amd), ('New RADV', 'aabb'))
            self.assertEqual(mock_run.call_count, 1)
            # Second call hits updated cache without invoking vulkaninfo.
            self.assertEqual(r.resolve_gpu_vulkan_info(amd), ('New RADV', 'aabb'))
            self.assertEqual(mock_run.call_count, 1)

    def test_wine_env_dxvk_d3d8_nvapi_grouped_overrides_and_vkd3d_merge(self):
        nvidia = r.Gpu('card0', '', '', '0000:01:00.0', 0x10DE, 2, '', 'nvidia', True, '', 'NVIDIA')
        profile = self.mgr.load('game', overrides={
            'runtime': {
                'type': 'umu',
                'wine': {'dxvk': True, 'vkd3d': True, 'dxvk_nvapi': True, 'vkd3d_config': 'upload_hvv'},
            },
            'graphics': {'raytracing': True, 'vsync': 'on'},
            'performance': {'mangohud': True},
            'env': {'VKD3D_CONFIG': 'force_static_cbv', 'WINEDLLOVERRIDES': 'd3d11,foo=n'},
        })
        with patch.object(r, 'gpus', return_value=(nvidia,)), \
             patch.object(r, 'vulkan_icds', return_value=()), \
             patch.object(r, 'have', return_value=True):
            builder = r.EnvironmentBuilder(profile, r.resolve_paths(profile), dry_run=True)
            builder.env['WAYLAND_DISPLAY'] = 'wayland-1'
            env = builder.build(under_gamescope=False)
        self.assertEqual(env.get('DXVK_NVAPIHACK'), '0')
        self.assertEqual(env.get('PROTON_ENABLE_NGX_UPDATER'), '1')
        self.assertEqual(env.get('VKD3D_CONFIG'), 'upload_hvv,force_static_cbv,dxr,dxr11')
        self.assertNotIn('MANGOHUD_CONFIG', env)
        ov = env.get('WINEDLLOVERRIDES', '')
        self.assertIn('d3d8', ov)
        self.assertIn('nvapi,nvapi64,nvml,nvofapi64=n', ov)

    def test_runtime_shim_not_injected_for_non_mono_dwarfs_by_default(self):
        (self.root / 'game.dwarfs').write_bytes(b'DWARFS')
        shim = self.root / 'runner_shim.so'
        shim.write_bytes(b'so')
        profile = self.mgr.load('game', overrides={
            'paths': {'dwarfs_image': 'game.dwarfs'},
            'runner': {'enable_io_shim': True, 'shim_readonly_assets': False},
        })
        with patch.object(r, 'RUNNER_SHIM_BIN', shim):
            b1 = r.EnvironmentBuilder(profile, r.resolve_paths(profile), dry_run=True)
            b1.stage_runtime_shims()
            self.assertIsNone(b1.shim_path)
            self.assertNotIn(str(shim), b1.env.get('LD_PRELOAD', ''))

            p2 = self.mgr.load('game', overrides={
                'paths': {'dwarfs_image': 'game.dwarfs'},
                'runner': {'enable_io_shim': True, 'shim_readonly_assets': True},
            })
            b2 = r.EnvironmentBuilder(p2, r.resolve_paths(p2), dry_run=True)
            b2.stage_runtime_shims()
            self.assertEqual(b2.shim_path, shim)
            self.assertEqual(b2.env.get('MASTER_RUNNER_SHIM_READONLY_ASSETS'), '1')

    def test_config_patcher_gamescope_ini_types_and_native_targets(self):
        ini_file = self.root / 'settings.ini'
        ini_file.write_text('[Video]\nKey=1\nKey=2\n', encoding='utf-8')
        json_file = self.root / 'AppData/Local/cfg.json'
        profile = self.mgr.load('game', overrides={
            'runtime': {'type': 'native'},
            'graphics': {'gamescope': {'enabled': True, 'width': 1280, 'height': 720,
                                       'output_width': 2560, 'output_height': 1440, 'refresh_rate': 120}},
            'config_patches': [
                {'file': 'settings.ini', 'format': 'ini', 'set': {'Video.Res': '{width}x{height}@{refresh}'}},
                {'file': 'AppData/Local/cfg.json', 'format': 'json', 'set': {'HeightStr': '{height}', 'Count': 4}},
            ],
        })
        paths = r.resolve_paths(profile)
        r.ConfigPatcher.apply(profile, paths, env={'MASTER_RUNNER_DISPLAY_WIDTH': '2560',
                                                   'MASTER_RUNNER_DISPLAY_HEIGHT': '1440'},
                              under_gamescope=True, dry_run=False)
        ini_text = ini_file.read_text(encoding='utf-8')
        self.assertIn('Res=1280x720@120', ini_text)
        self.assertNotIn('Res = ', ini_text)
        self.assertTrue(json_file.is_file())
        parsed = json.loads(json_file.read_text(encoding='utf-8'))
        self.assertEqual(parsed['HeightStr'], '720')
        self.assertIsInstance(parsed['HeightStr'], str)
        self.assertEqual(parsed['Count'], 4)

    def test_wine_user_reg_fast_path_guards_and_no_manifest_bak(self):
        prefix = r.WinePrefix(self.root / 'wine_pfx')
        prefix.path.mkdir()
        (prefix.path / 'system.reg').write_text('WINE REGISTRY Version 2\n#arch=win64\n', encoding='utf-8')
        (prefix.path / 'user.reg').write_text(
            'WINE REGISTRY Version 2\n\n'
            '[Software\\\\Wine\\\\WineDbg] 123\n"ShowCrashDialog"=dword:00000000\n\n'
            '[Software\\\\Wine\\\\DllOverrides] 123\n"winemenubuilder.exe"=""\n\n'
            '[Software\\\\Wine\\\\Drivers] 123\n"Graphics"="wayland"\n',
            encoding='utf-8',
        )
        self.assertTrue(prefix.is_wine_only_prefix())
        with patch.object(r, 'run_cmd') as mock_run:
            prefix.suppress_crash_dialogs({})
            prefix.set_graphics_driver('wayland', {})
            mock_run.assert_not_called()

        # Proton/UMU refuses to upgrade an existing standalone Wine prefix in place.
        umu_prof = self.mgr.load('game', overrides={
            'runtime': {'type': 'umu', 'wine': {'prefix_dir': str(prefix.path)}},
        })
        with self.assertRaises(r.ConfigError):
            r.EnvironmentBuilder(umu_prof, r.resolve_paths(umu_prof), dry_run=True).stage_wine(
                under_gamescope=False
            )

        # Disallowed filesystem detection via MountTable.
        tbl = r.MountTable()
        tbl._by_target = {str(self.root): r.MountEntry(1, 0, '0:1', '/', self.root, '', 'exfat', '/dev/sdb1', '')}
        with patch.object(r, 'mount_table', return_value=tbl):
            self.assertEqual(r.is_disallowed_fs(prefix.path), 'exfat')

        # nvofapi64.dll belongs solely to dxvk-nvapi, not NVNGX_DLLS, and manifests create no .bak.
        self.assertNotIn('nvofapi64.dll', r.NVNGX_DLLS)
        nvapi_src = self.root / 'data/lutris/runtime/dxvk-nvapi/1.0/x64'
        nvapi_src.mkdir(parents=True)
        for dll in ('nvapi64.dll', 'nvofapi64.dll', 'nvml.dll'):
            (nvapi_src / dll).write_bytes(b'nvapi')
        nv_wine = self.root / 'nvidia/wine'
        nv_wine.mkdir(parents=True)
        (nv_wine / 'nvngx.dll').write_bytes(b'dlss')
        (nv_wine / 'nvofapi64.dll').write_bytes(b'driver-copy')
        sys32 = prefix.drive_c / 'windows/system32'
        sys32.mkdir(parents=True)
        with patch.object(r, 'XDG_DATA_HOME', self.root / 'data'), \
             patch.object(r, 'nvidia_wine_dirs', return_value=(nv_wine,)), \
             patch.object(r, 'discover_proton_builds', return_value=()):
            prefix.link_translators(want_dxvk=False, want_vkd3d=False, want_nvapi=True, want_dlss=True)
            prefix.link_translators(want_dxvk=False, want_vkd3d=False, want_nvapi=True, want_dlss=True)
        self.assertEqual((sys32 / 'nvofapi64.dll').read_bytes(), b'nvapi')
        self.assertEqual((sys32 / 'nvml.dll').read_bytes(), b'nvapi')
        self.assertEqual((sys32 / 'nvngx.dll').read_bytes(), b'dlss')
        self.assertFalse((prefix.path / '.master-runner-dlls.json.master-runner.bak').exists())

    def test_supervisor_bounds_cgroup_probe_deadline(self):
        proc = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(5)'], process_group=0)
        self.addCleanup(lambda: (proc.kill(), proc.wait()))
        sup = r.Supervisor(proc, scope_unit='master-runner-missing.scope')
        sup._probe_deadline = time.monotonic() - 1.0
        with patch.object(r, 'cgroup_of', return_value=sup._own_cgroup):
            self.assertIsNone(sup.cgroup)
            self.assertTrue(sup._cgroup_probed)

    def test_scaffolder_dwarfs_tree_and_canonical_presets(self):
        game_dir = self.root / 'MyCoolGame'
        (game_dir / 'files').mkdir(parents=True)
        (game_dir / 'files/game.dwarfs').write_bytes(b'DWARFS')
        (game_dir / 'files/dwarfs-tree').write_text(
            'Engine/Binaries/Win64/MyCoolGame.exe\nVC_redist.x64.exe\nunins000.exe\n',
            encoding='utf-8',
        )
        facts = r.Scaffolder.analyse(game_dir)
        self.assertEqual(facts['dwarfs'], 'files/game.dwarfs')
        self.assertEqual(facts['engine'], 'unreal5')
        self.assertEqual(facts['exe'], 'Engine/Binaries/Win64/MyCoolGame.exe')
        self.assertTrue(facts['vc_redist'])
        out = r.Scaffolder.scaffold(self.mgr, game_dir, pid='mycool', name=None, preset=None,
                                    out=None, overwrite=True, install=False)
        self.assertIn('extends = "base_unreal_engine_5"', out.read_text(encoding='utf-8'))

    def test_cmd_list_json_includes_enriched_fields(self):
        buf = io.StringIO()
        with redirect_stdout(buf):
            rc = r.cmd_list(self.mgr, show_all=True, as_json=True)
        self.assertEqual(rc, 0)
        rows = json.loads(buf.getvalue())
        self.assertEqual(len(rows), 1)
        for key in ('id', 'name', 'runtime', 'icon', 'gpu', 'genre', 'mount_state', 'uses_dwarfs'):
            self.assertIn(key, rows[0])


class ShimAndRofiTests(unittest.TestCase):
    @unittest.skipUnless(shutil.which('gcc'), 'gcc required to compile runner_shim.c')
    def test_runner_shim_openat_statx_and_wrapper_exclusion(self):
        shim_src = SOURCE.parent / 'lib/runner_shim.c'
        with tempfile.TemporaryDirectory(prefix='runner-shim-test-') as tmp:
            td = Path(tmp)
            shim_so = td / 'runner_shim.so'
            subprocess.run(['gcc', '-O2', '-fPIC', '-shared', '-Wall', '-Wextra',
                            str(shim_src), '-o', str(shim_so), '-ldl'], check=True)
            probe_c = td / 'probe.c'
            probe_bin = td / 'game_probe'
            probe_c.write_text(r'''
#define _GNU_SOURCE
#include <fcntl.h>
#include <stdio.h>
#include <sys/stat.h>
#include <unistd.h>
int main(int argc, char **argv) {
    int fd1 = openat(AT_FDCWD, argv[1], O_RDWR);
    int fd2 = openat(AT_FDCWD, argv[1], O_RDWR);
    int fd3 = open(argv[2], O_RDWR);
    int m1 = fcntl(fd1, F_GETFL) & O_ACCMODE;
    int m3 = fcntl(fd3, F_GETFL) & O_ACCMODE;
    struct stat st1 = {0}, st2 = {0};
    struct statx sx1 = {0}, sx2 = {0}, sxp = {0};
    fstat(fd1, &st1);
    fstat(fd2, &st2);
    statx(fd1, "", AT_EMPTY_PATH, STATX_INO, &sx1);
    statx(fd2, "", AT_EMPTY_PATH, STATX_INO, &sx2);
    statx(AT_FDCWD, argv[1], 0, STATX_INO, &sxp);
    printf("%d %d %lu %lu %llu %llu %llu\n",
           m1 == O_RDONLY, m3 == O_RDWR,
           (unsigned long)st1.st_ino, (unsigned long)st2.st_ino,
           (unsigned long long)sx1.stx_ino, (unsigned long long)sx2.stx_ino,
           (unsigned long long)sxp.stx_ino);
    return 0;
}
''', encoding='utf-8')
            subprocess.run(['gcc', '-O2', str(probe_c), '-o', str(probe_bin)], check=True)
            pak = td / 'archive.pak'
            sav = td / 'save.sav'
            pak.write_bytes(b'data')
            sav.write_bytes(b'save')
            env = dict(os.environ, LD_PRELOAD=str(shim_so),
                       MASTER_RUNNER_SHIM_READONLY_ASSETS='1',
                       MASTER_RUNNER_SHIM_MONO_INODES='1', MONO_PATH='/tmp')
            out = subprocess.check_output([str(probe_bin), str(pak), str(sav)], env=env, text=True).split()
            self.assertEqual(out[0], '1')  # .pak demoted to O_RDONLY via openat
            self.assertEqual(out[1], '1')  # .sav stays O_RDWR
            self.assertNotEqual(out[2], out[3])  # fstat inodes isolated
            self.assertNotEqual(out[4], out[5])  # statx AT_EMPTY_PATH inodes isolated
            self.assertEqual(int(out[6]), pak.stat().st_ino)  # path-based statx untouched
            # Excluded wrapper (python*) must NOT demote .pak opens.
            py_check = subprocess.check_output(
                [sys.executable, '-c',
                 f'import fcntl, os; fd=os.open({str(pak)!r}, os.O_RDWR); '
                 'print((fcntl.fcntl(fd, fcntl.F_GETFL) & os.O_ACCMODE) == os.O_RDWR)'],
                env=env, text=True,
            ).strip()
            self.assertEqual(py_check, 'True')

    def test_rofi_script_syntax_and_rofi_mode_smoke(self):
        script = SOURCE.parent / 'rofi/rofi_game_runner.sh'
        syn = subprocess.run(['bash', '-n', str(script)], capture_output=True, text=True)
        self.assertEqual(syn.returncode, 0, syn.stderr)
        with tempfile.TemporaryDirectory(prefix='runner-rofi-test-') as tmp:
            td = Path(tmp)
            log = td / 'invoked.txt'
            mock_master = td / 'mock_master.py'
            mock_master.write_text(
                f'import json, sys\n'
                f'if "list" in sys.argv:\n'
                f'    print(json.dumps([{{"id":"demo","name":"Demo & <1> \\"a\\" \'b\'","icon":"input-gaming",'
                f'"runtime":"native","gpu":"auto","genre":"Action","mount_state":"unmounted","installed":True}}]))\n'
                f'else:\n'
                f'    open({str(log)!r}, "a").write(" ".join(sys.argv[1:]) + "\\n")\n',
                encoding='utf-8',
            )
            base_env = dict(os.environ, MASTER_RUNNER=str(mock_master),
                            HYPRLAND_INSTANCE_SIGNATURE='', UWSM_ID='')
            r0 = subprocess.run(['bash', str(script), '--rofi-mode'],
                                env={**base_env, 'ROFI_RETV': '0'}, capture_output=True, text=True)
            self.assertEqual(r0.returncode, 0, r0.stderr)
            self.assertIn('info\x1fdemo', r0.stdout)
            self.assertIn('Demo &amp; &lt;1&gt; &quot;a&quot; &apos;b&apos;', r0.stdout)
            for retv in ('1', '12'):
                r1 = subprocess.run(['bash', str(script), '--rofi-mode'],
                                    env={**base_env, 'ROFI_RETV': retv, 'ROFI_INFO': 'demo'},
                                    capture_output=True, text=True)
                self.assertEqual(r1.returncode, 0, r1.stderr)
                self.assertNotIn('local:', r1.stderr)


class GamingSetupTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        setup_path = SOURCE.parent.parent / 'gaming_setup.py'
        gs_spec = importlib.util.spec_from_file_location('gaming_setup_target', setup_path)
        cls.gs = importlib.util.module_from_spec(gs_spec)
        sys.modules[gs_spec.name] = cls.gs
        gs_spec.loader.exec_module(cls.gs)

    def test_detect_gpus_skips_virtual_drm_without_device_symlink(self):
        with tempfile.TemporaryDirectory(prefix='gs-drm-') as tmp:
            drm = Path(tmp) / 'drm'
            (drm / 'card0').mkdir(parents=True)  # no device symlink (like vkms)
            pci = Path(tmp) / 'pci'
            pci.mkdir()
            orig_path = self.gs.Path
            def fake_path(arg):
                if arg == '/sys/class/drm':
                    return drm
                if arg == '/sys/bus/pci/devices':
                    return pci
                return orig_path(arg)
            with patch.object(self.gs, 'Path', side_effect=fake_path):
                self.assertEqual(self.gs.detect_gpus(), [])

    def test_get_gpu_packages_hybrid_includes_implicit_layers_and_drops_x11_settings(self):
        amd_igpu = self.gs.GPUInfo('/dev/dri/card0', '0000:05:00.0', '0x1022', 'AMD', 'AMD iGPU', 1, 'amdgpu')
        nv_dgpu = self.gs.GPUInfo('/dev/dri/card1', '0000:01:00.0', '0x10de', 'NVIDIA', 'RTX', 0, 'nvidia')
        pkgs, _ = self.gs.get_gpu_packages([amd_igpu, nv_dgpu])
        self.assertIn('vulkan-mesa-implicit-layers', pkgs)
        self.assertIn('lib32-vulkan-mesa-implicit-layers', pkgs)
        self.assertIn('nvidia-prime', pkgs)
        self.assertNotIn('nvidia-settings', pkgs)

    def test_enable_multilib_scopes_active_options_to_options_section(self):
        with tempfile.TemporaryDirectory(prefix='gs-pac-') as tmp:
            conf = Path(tmp) / 'pacman.conf'
            conf.write_text(
                '[options]\n#Color\n#ParallelDownloads = 5\n\n'
                '[custom]\nColor = 1\n\n'
                '#[multilib]\n#Include = /etc/pacman.d/mirrorlist\n',
                encoding='utf-8',
            )
            ctx = self.gs.SetupContext(dry_run=False, auto_yes=True)
            captured: list[str] = []
            def fake_install(_ctx, src, _dst, _desc):
                captured.append(src.read_text(encoding='utf-8'))
            def fake_subproc(cmd, **kw):
                if 'pacman-conf' in cmd:
                    txt = Path(cmd[cmd.index('--config') + 1]).read_text(encoding='utf-8')
                    ok = '\n[multilib]\n' in txt
                    return subprocess.CompletedProcess(cmd, 0 if ok else 1, 'https://mirror\n' if ok else '', '')
                return subprocess.CompletedProcess(cmd, 0, '', '')
            with patch.object(self.gs.subprocess, 'run', side_effect=fake_subproc), \
                 patch.object(self.gs, 'run_command', return_value=True), \
                 patch.object(self.gs, 'install_configuration', side_effect=fake_install):
                self.assertTrue(self.gs.enable_multilib_and_optimizations(ctx, conf))
            self.assertEqual(len(captured), 1)
            self.assertIn('\nColor\n', captured[0])
            self.assertIn('\nParallelDownloads = 5\n', captured[0])
            self.assertIn('\n[multilib]\nInclude = /etc/pacman.d/mirrorlist\n', captured[0])
            self.assertNotIn('#[multilib]', captured[0])

    def test_detect_gpus_skips_vfio_bmc_and_software_drivers(self):
        with tempfile.TemporaryDirectory(prefix='gs-vfio-') as tmp:
            pci = Path(tmp) / 'pci'
            drm = Path(tmp) / 'drm'
            drv_root = Path(tmp) / 'drv'
            pci.mkdir()
            drm.mkdir()
            for name in ('i915', 'vfio-pci', 'ast', 'simpledrm'):
                (drv_root / name).mkdir(parents=True)

            def add_dev(slot: str, vid: str, did: str, boot: str, drv: str | None) -> None:
                d = pci / slot
                d.mkdir()
                (d / 'class').write_text('0x030000\n', encoding='utf-8')
                (d / 'vendor').write_text(f'{vid}\n', encoding='utf-8')
                (d / 'device').write_text(f'{did}\n', encoding='utf-8')
                (d / 'boot_vga').write_text(f'{boot}\n', encoding='utf-8')
                if drv is not None:
                    (d / 'driver').symlink_to(drv_root / drv)

            add_dev('0000:00:02.0', '0x8086', '0x46a6', '1', 'i915')
            add_dev('0000:01:00.0', '0x10de', '0x25a0', '0', 'vfio-pci')
            add_dev('0000:02:00.0', '0x1a03', '0x2000', '0', 'ast')
            add_dev('0000:03:00.0', '0x8086', '0x9999', '0', 'simpledrm')
            add_dev('0000:04:00.0', '0x1002', '0x744c', '0', None)  # unbound real dGPU

            orig_path = self.gs.Path
            def fake_path(arg):
                if arg == '/sys/class/drm':
                    return drm
                if arg == '/sys/bus/pci/devices':
                    return pci
                return orig_path(arg)

            with patch.object(self.gs, 'Path', side_effect=fake_path):
                devs = self.gs.detect_gpus()
            self.assertEqual([d.pci_slot for d in devs], ['0000:00:02.0', '0000:04:00.0'])

    def test_runtime_dlls_present_detects_flat_ge_proton_layout(self):
        with tempfile.TemporaryDirectory(prefix='gs-proton-') as tmp:
            data = Path(tmp)
            for tech, dlls in (
                ('dxvk', ('d3d11.dll', 'dxgi.dll', 'd3d9.dll')),
                ('vkd3d-proton', ('d3d12.dll',)),
                ('nvapi', ('nvapi64.dll',)),
            ):
                base = data / 'Steam/compatibilitytools.d/GE-Proton11-6-x86_64/files/lib64/wine' / tech
                base.mkdir(parents=True)
                for dll in dlls:
                    (base / dll).write_bytes(b'MZ')
            with patch.object(self.gs, 'xdg_data_home', return_value=data):
                self.assertTrue(self.gs._runtime_dlls_present('dxvk', ('d3d11.dll', 'dxgi.dll', 'd3d9.dll')))
                self.assertTrue(self.gs._runtime_dlls_present('vkd3d', ('d3d12.dll',)))
                self.assertTrue(self.gs._runtime_dlls_present('dxvk-nvapi', ('nvapi64.dll',)))

    def test_verify_vulkan_catches_disabled_secondary_nvidia_icd(self):
        intel = self.gs.GPUInfo('/dev/dri/card0', '0000:00:02.0', '0x8086', 'Intel', 'Iris Xe', 1, 'i915')
        nvidia = self.gs.GPUInfo('/dev/dri/card1', '0000:01:00.0', '0x10de', 'NVIDIA', 'RTX', 0, 'nvidia')
        ctx = self.gs.SetupContext(dry_run=False, auto_yes=True)

        def fake_manifests(vkey):
            if vkey == 'intel':
                return [Path('/usr/share/vulkan/icd.d/intel_icd.json')], []
            return [], [Path('/usr/share/vulkan/icd.d/nvidia_icd.json_inactive')]

        def fake_subproc(cmd, **_kw):
            return subprocess.CompletedProcess(cmd, 0, 'deviceName = Intel(R) Iris(R) Xe\n', '')

        with patch.object(self.gs, '_vulkan_icd_manifests', side_effect=fake_manifests), \
             patch.object(self.gs.subprocess, 'run', side_effect=fake_subproc):
            self.gs.verify_vulkan(ctx, [intel, nvidia])
        self.assertEqual(len(ctx.failures), 1)
        self.assertIn('nvidia_icd.json_inactive', ctx.failures[0])


class DBusTests(unittest.TestCase):
    def test_marshalling_roundtrips(self):
        for signature, value in [('s', 'λ'), ('a{sv}', {'a': ('s', 'λ'), 'b': ('u', 42)}),
                                 ('a(usu)', [(1, 'one', 2), (3, 'three', 4)]),
                                 ('as', []), ('ay', list(range(255))), ('(yxt)', (255, -123, 456))]:
            with self.subTest(signature=signature):
                writer = r._Writer()
                writer.write(signature, value)
                observed = r._Reader(bytes(writer.buf)).read(signature)
                expected = {'a': 'λ', 'b': 42} if signature == 'a{sv}' else value
                self.assertEqual(observed, expected)

    def test_real_session_bus_protocol(self):
        connection = r.DBusConnection(r.session_bus_address())
        self.addCleanup(connection.close)
        (names,) = connection.call('org.freedesktop.DBus', '/org/freedesktop/DBus',
                                   'org.freedesktop.DBus', 'ListNames', '', (), reply_sig='as')
        self.assertIn(connection.unique_name, names)

    def test_unclaimed_received_fds_are_closed(self):
        left, right = socket.socketpair()
        self.addCleanup(left.close)
        self.addCleanup(right.close)
        conn = object.__new__(r.DBusConnection)
        conn._sock, conn._serial, conn.unique_name = left, 0, ''
        read_fd, write_fd = os.pipe()
        self.addCleanup(os.close, read_fd)
        self.addCleanup(os.close, write_fd)
        writer = r._Writer()
        writer.buf += r.struct.pack('<BBBBII', ord('l'), 2, 0, 1, 0, 999)
        writer.write('a(yv)', [(5, ('u', 1)), (9, ('u', 1))])
        writer.align(8)
        right.sendmsg([bytes(writer.buf)], [(socket.SOL_SOCKET, socket.SCM_RIGHTS, array.array('i', [read_fd]))])
        before = set(os.listdir('/proc/self/fd'))
        self.assertEqual(conn.call('dest', '/path', 'interface', 'member', '', ()), ())
        self.assertEqual(set(os.listdir('/proc/self/fd')), before)

    def test_trickled_reply_obeys_total_timeout(self):
        left, right = socket.socketpair()
        self.addCleanup(left.close)
        self.addCleanup(right.close)
        conn = object.__new__(r.DBusConnection)
        conn._sock, conn._serial, conn.unique_name = left, 0, ''
        def trickle():
            try:
                for _ in range(12):
                    right.sendall(b'l')
                    time.sleep(.03)
            except OSError:
                pass
        worker = threading.Thread(target=trickle)
        worker.start()
        started = time.monotonic()
        with self.assertRaises((r.DBusError, TimeoutError, OSError)):
            conn.call('dest', '/path', 'interface', 'member', '', (), timeout=.08)
        elapsed = time.monotonic() - started
        left.close()
        worker.join(timeout=1)
        self.assertLess(elapsed, .25)


if __name__ == '__main__':
    unittest.main()
