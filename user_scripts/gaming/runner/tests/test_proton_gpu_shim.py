#!/usr/bin/env python3.15
"""Standalone Phase 6 verification suite for master_runner.py, runner_shim.c, and configs."""

from __future__ import annotations

from contextlib import redirect_stdout
import importlib.util
import io
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import time
import tomllib
import unittest
from unittest.mock import patch

RUNNER_DIR = Path(__file__).resolve().parents[1]
RUNNER_SRC = RUNNER_DIR / "master_runner.py"
SHIM_SRC = RUNNER_DIR / "lib" / "runner_shim.c"

spec = importlib.util.spec_from_file_location("mr_verify", RUNNER_SRC)
assert spec and spec.loader
r = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = r
spec.loader.exec_module(r)
r.Log.level = r.Verbosity.QUIET


def make_gpu(
    card: str,
    pci: str,
    vid: int,
    did: int,
    driver: str,
    boot: bool,
    model: str,
) -> r.Gpu:
    return r.Gpu(card, "", f"/dev/dri/{card}", pci, vid, did, "0000:0000", driver, boot, "0x00", model)


class ConfigAndSchemaTests(unittest.TestCase):
    def setUp(self):
        td = tempfile.TemporaryDirectory(prefix="mr-verify-cfg-")
        self.addCleanup(td.cleanup)
        self.root = Path(td.name)
        (self.root / "profiles").mkdir()
        (self.root / "profiles" / "game.toml").write_text(
            f'[paths]\ngame_dir = {json.dumps(str(self.root))}\nexecutable = "game.bin"\n',
            encoding="utf-8",
        )
        self.mgr = r.ProfileManager(self.root)

    def test_repo_config_presets_and_templates_parse_and_align(self):
        real_mgr = r.ProfileManager(RUNNER_DIR)
        gcfg = real_mgr.global_config
        self.assertEqual(gcfg["storage"]["dwarfs_tidy_max_age"], "30m")
        self.assertIs(gcfg["graphics"]["low_latency"], False)
        self.assertEqual(gcfg["runtime"]["wine"]["desktop_integration"], "preserve")
        self.assertEqual(gcfg["runtime"]["umu"]["use_umu"], "auto")
        for preset_name in (
            "base_native",
            "base_unity_native",
            "base_wine_dxvk",
            "base_unreal_engine_5",
            "base_proton",
            "base_proton_umu",
        ):
            p = RUNNER_DIR / "presets" / f"{preset_name}.toml"
            self.assertTrue(p.is_file(), f"missing preset on disk: {p}")
            merged = real_mgr.preset(preset_name)
            self.assertIsInstance(merged, dict)
            if preset_name in ("base_native", "base_wine_dxvk"):
                self.assertEqual(merged["storage"]["dwarfs_tidy_max_age"], "30m")

        for tmpl in ("_template.toml", "_template_game_installer.toml"):
            with open(RUNNER_DIR / "profiles" / tmpl, "rb") as fh:
                doc = tomllib.load(fh)
            self.assertIn("runtime", doc)

    def test_union_types_and_new_enums_validate_strictly(self):
        # Valid union & enum values
        for ov in (
            {"runtime": {"wine": {"dxvk_nvapi": True}}},
            {"runtime": {"wine": {"dxvk_nvapi": False}}},
            {"runtime": {"wine": {"dxvk_nvapi": "auto"}}},
            {"runtime": {"wine": {"dpi": 0}}},
            {"runtime": {"wine": {"dpi": 144}}},
            {"runtime": {"wine": {"dpi": "auto"}}},
            {"runtime": {"wine": {"desktop_integration": "isolated"}}},
            {"runtime": {"wine": {"desktop_integration": "home"}}},
            {"runtime": {"umu": {"use_umu": "never", "verb": "run", "store": "gog"}}},
            {"graphics": {"vsync": "mailbox", "low_latency": True}},
        ):
            prof = self.mgr.load("game", overrides=ov, use_cache=False)
            self.assertEqual(prof.pid, "game")

        # Invalid values must raise ConfigError
        for bad in (
            {"runtime": {"wine": {"dxvk_nvapi": "always"}}},
            {"runtime": {"wine": {"dxvk_nvapi": 1}}},
            {"runtime": {"wine": {"dpi": -10}}},
            {"runtime": {"wine": {"dpi": True}}},
            {"runtime": {"wine": {"dpi": "big"}}},
            {"runtime": {"wine": {"desktop_integration": "symlink"}}},
            {"runtime": {"umu": {"use_umu": "sometimes"}}},
            {"runtime": {"umu": {"verb": "bogus"}}},
            {"graphics": {"vsync": "triple"}},
        ):
            with self.subTest(bad=bad), self.assertRaises(r.ConfigError):
                self.mgr.load("game", overrides=bad, use_cache=False)


class GpuIcdAndHybridTests(unittest.TestCase):
    def setUp(self):
        td = tempfile.TemporaryDirectory(prefix="mr-verify-gpu-")
        self.addCleanup(td.cleanup)
        self.root = Path(td.name)
        (self.root / "profiles").mkdir()
        (self.root / "profiles" / "game.toml").write_text(
            f'[paths]\ngame_dir = {json.dumps(str(self.root))}\nexecutable = "game.exe"\n',
            encoding="utf-8",
        )
        self.mgr = r.ProfileManager(self.root)
        self.intel = make_gpu("card0", "0000:00:02.0", 0x8086, 0x46A6, "i915", True, "Intel Iris Xe")
        self.nvidia = make_gpu("card1", "0000:01:00.0", 0x10DE, 0x25A0, "nvidia", False, "RTX 3050 Ti")
        self.amd_apu = make_gpu("card0", "0000:c4:00.0", 0x1002, 0x15BF, "amdgpu", True, "AMD Radeon 780M")
        self.amd_dgpu = make_gpu("card1", "0000:03:00.0", 0x1002, 0x744C, "amdgpu", False, "AMD RX 7900 XTX")

    def test_topology_gpu_classification(self):
        with patch.object(r, "gpus", return_value=(self.amd_apu, self.amd_dgpu)):
            self.assertIs(r.select_gpu("integrated"), self.amd_apu)
            self.assertIs(r.select_gpu("discrete"), self.amd_dgpu)
            self.assertIs(r.select_gpu("auto"), self.amd_dgpu)

    def test_nova_driver_and_non_3d_drivers_classified_cleanly(self):
        nova = make_gpu("card1", "0000:01:00.0", 0x10DE, 0x25A0, "nova_drm", False, "RTX Nova")
        bmc = make_gpu("card2", "0000:04:00.0", 0x1A03, 0x2000, "ast", False, "ASPEED BMC")
        vesa = make_gpu("card3", "0000:05:00.0", 0x8086, 0x46A6, "vesadrm", False, "VESA FB")
        vfio = make_gpu("card4", "0000:06:00.0", 0x10DE, 0x25A0, "vfio-pci", False, "VFIO RTX")
        self.assertEqual(nova.vendor, "nouveau")
        self.assertFalse(nova.is_nvidia)
        self.assertFalse(nova.is_software)
        for unusable in (bmc, vesa, vfio):
            self.assertTrue(unusable.is_software)
        with patch.object(r, "gpus", return_value=(self.intel, bmc, vesa, vfio)):
            self.assertIs(r.select_gpu("auto"), self.intel)
            self.assertIs(r.select_gpu("discrete"), self.intel)

    def test_aq_drm_devices_sets_compositor_primary_without_corrupting_topology(self):
        with patch.object(r, "gpus", return_value=(self.intel, self.nvidia)), \
             patch.dict(os.environ, {"AQ_DRM_DEVICES": "/dev/dri/card1:/dev/dri/card0"}):
            self.assertIs(r.select_gpu("primary"), self.nvidia)
            self.assertIs(r.select_gpu("integrated"), self.intel)
            self.assertIs(r.select_gpu("discrete"), self.nvidia)
            prof = self.mgr.load("game", overrides={"graphics": {"gpu": "auto"}}, use_cache=False)
            self.assertIs(r.profile_gpu(prof, under_gamescope=True), self.nvidia)

    def test_same_vendor_icd_disambiguation(self):
        anv = r.VulkanICD(Path("/usr/share/vulkan/icd.d/intel_icd.x86_64.json"), "libvulkan_intel.so", "1.4.0", "intel", False)
        hasvk = r.VulkanICD(Path("/usr/share/vulkan/icd.d/intel_hasvk_icd.x86_64.json"), "libvulkan_intel_hasvk.so", "1.3.0", "intel", False)
        radv = r.VulkanICD(Path("/usr/share/vulkan/icd.d/radeon_icd.x86_64.json"), "libvulkan_radeon.so", "1.4.0", "amd", False)
        amdvlk = r.VulkanICD(Path("/usr/share/vulkan/icd.d/amd_icd64.json"), "amdvlk64.so", "1.4.0", "amd", False)

        with patch.object(r, "vulkan_icds", return_value=(hasvk, anv, amdvlk, radv)):
            self.assertEqual(self.intel.icds(prefer_modern=True), [anv])
            self.assertEqual(self.amd_dgpu.icds(prefer_modern=True), [radv])
            self.assertEqual(r.EnvironmentBuilder._resolve_icds(self.intel, "hasvk"), [hasvk])
            self.assertEqual(r.EnvironmentBuilder._resolve_icds(self.amd_dgpu, "amdvlk"), [amdvlk])

    def test_inactive_nvidia_vulkan_vs_wined3d_and_auto_fallback(self):
        anv = r.VulkanICD(Path("/usr/share/vulkan/icd.d/intel_icd.x86_64.json"), "libvulkan_intel.so", "1.4.0", "intel", False)
        nv_inactive = r.VulkanICD(Path("/usr/share/vulkan/icd.d/nvidia_icd.json_inactive"), "libGLX_nvidia.so.0", "1.4.0", "nvidia", False)
        nv_egl_inactive = Path("/usr/share/glvnd/egl_vendor.d/10_nvidia.json_inactive")
        intel_inactive = r.VulkanICD(Path("/usr/share/vulkan/icd.d/intel_icd.json_inactive"), "libvulkan_intel.so", "1.4.0", "intel", False)

        # A. Inactive NVIDIA Vulkan + EGL manifests -> user-cached NVIDIA Vulkan + EGL for both discrete and auto
        with patch.object(r, "gpus", return_value=(self.intel, self.nvidia)), \
             patch.object(r, "vulkan_icds", return_value=(anv,)), \
             patch.object(r, "inactive_vulkan_icds", return_value=(nv_inactive,)), \
             patch.object(r, "find_nvidia_egl_manifest", return_value=None), \
             patch.object(r, "inactive_egl_vendors", return_value=(nv_egl_inactive,)), \
             patch.object(r, "resolve_gpu_vulkan_info", return_value=("NVIDIA GeForce RTX 3050 Ti", "aabbcc")):
            for mode in ("discrete", "auto"):
                with self.subTest(mode=mode):
                    prof_nv = self.mgr.load(
                        "game",
                        overrides={"runtime": {"type": "wine", "wine": {"dxvk": True}}, "graphics": {"gpu": mode}},
                        use_cache=False,
                    )
                    b_nv = r.EnvironmentBuilder(prof_nv, r.resolve_paths(prof_nv), dry_run=True)
                    b_nv.stage_gpu(under_gamescope=False)
                    self.assertIs(b_nv.gpu, self.nvidia)
                    self.assertTrue(b_nv.needs_nvidia_vk_cache)
                    self.assertTrue(b_nv.needs_nvidia_egl_cache)
                    self.assertEqual(b_nv.env["VK_DRIVER_FILES"], str(r.cached_nvidia_vulkan_manifest()))
                    self.assertEqual(b_nv.env["__EGL_VENDOR_LIBRARY_FILENAMES"], str(r.cached_nvidia_egl_manifest()))
                    self.assertEqual(b_nv.env["DXVK_FILTER_DEVICE_NAME"], "NVIDIA GeForce RTX 3050 Ti")

        # B. Truly unrecoverable inactive/missing ICD -> discrete+DXVK raises ConfigError, auto falls back
        with patch.object(r, "gpus", return_value=(self.intel, self.nvidia)), \
             patch.object(r, "vulkan_icds", return_value=(anv,)), \
             patch.object(r, "inactive_vulkan_icds", return_value=(nv_inactive,)), \
             patch.object(r, "nvidia_vulkan_library_present", return_value=False), \
             patch.object(r, "find_nvidia_egl_manifest", return_value=None), \
             patch.object(r, "inactive_egl_vendors", return_value=()), \
             patch.object(r, "nvidia_egl_library_present", return_value=False), \
             patch.object(r, "resolve_gpu_vulkan_info", return_value=("Intel(R) Iris(R) Xe", "112233")):
            prof_dxvk = self.mgr.load(
                "game",
                overrides={"runtime": {"type": "wine", "wine": {"dxvk": True}}, "graphics": {"gpu": "discrete"}},
                use_cache=False,
            )
            b1 = r.EnvironmentBuilder(prof_dxvk, r.resolve_paths(prof_dxvk), dry_run=True)
            with self.assertRaises(r.ConfigError) as ctx:
                b1.stage_gpu(under_gamescope=False)
            self.assertIn("nvidia_icd.json_inactive", str(ctx.exception))

            prof_auto = self.mgr.load(
                "game",
                overrides={"runtime": {"type": "wine", "wine": {"dxvk": True}}, "graphics": {"gpu": "auto"}},
                use_cache=False,
            )
            paths_auto = r.resolve_paths(prof_auto)
            b2 = r.EnvironmentBuilder(prof_auto, paths_auto, dry_run=True)
            b2.stage_gpu(under_gamescope=False)
            self.assertIs(b2.gpu, self.intel)
            self.assertEqual(b2.env["VK_DRIVER_FILES"], str(anv.manifest))
            gs_argv = r.PipelineBuilder(prof_auto, paths_auto, []).gamescope_argv(selected_gpu=b2.gpu)
            self.assertEqual(gs_argv[gs_argv.index("--prefer-vk-device") + 1], self.intel.vk_device_select)

        # C. Non-NVIDIA GPU with inactive ICD cannot be recovered via NVIDIA cache
        with patch.object(r, "gpus", return_value=(self.intel, self.nvidia)), \
             patch.object(r, "vulkan_icds", return_value=()), \
             patch.object(r, "inactive_vulkan_icds", return_value=(intel_inactive,)):
            prof_intel = self.mgr.load(
                "game",
                overrides={"runtime": {"type": "wine", "wine": {"dxvk": True}}, "graphics": {"gpu": "integrated"}},
                use_cache=False,
            )
            b_intel = r.EnvironmentBuilder(prof_intel, r.resolve_paths(prof_intel), dry_run=True)
            with self.assertRaises(r.ConfigError) as ctx_intel:
                b_intel.stage_gpu(under_gamescope=False)
            self.assertIn("intel_icd.json_inactive", str(ctx_intel.exception))

        # D. Explicit discrete + WineD3D succeeds, sets PRIME + GLX + cached EGL, omits MaxFramesAllowed
        with patch.object(r, "gpus", return_value=(self.intel, self.nvidia)), \
             patch.object(r, "vulkan_icds", return_value=(anv,)), \
             patch.object(r, "inactive_vulkan_icds", return_value=(nv_inactive,)), \
             patch.object(r, "find_nvidia_egl_manifest", return_value=None), \
             patch.object(r, "inactive_egl_vendors", return_value=(nv_egl_inactive,)):
            prof_gl = self.mgr.load(
                "game",
                overrides={
                    "runtime": {"type": "wine", "wine": {"dxvk": False, "vkd3d": False}},
                    "graphics": {"gpu": "discrete", "low_latency": False},
                    "performance": {"mangohud": False, "fps_limit": 60},
                },
                use_cache=False,
            )
            paths_gl = r.resolve_paths(prof_gl)
            b3 = r.EnvironmentBuilder(prof_gl, paths_gl, dry_run=False)
            b3.env["WAYLAND_DISPLAY"] = "wayland-1"
            with patch.object(r, "have", return_value=True):
                env3 = b3.build(under_gamescope=False)
            self.assertIs(b3.gpu, self.nvidia)
            self.assertEqual(env3["__NV_PRIME_RENDER_OFFLOAD"], "1")
            self.assertEqual(env3["__GLX_VENDOR_LIBRARY_NAME"], "nvidia")
            self.assertTrue(b3.needs_nvidia_egl_cache)
            self.assertFalse(b3.needs_nvidia_vk_cache)
            self.assertEqual(env3["__EGL_VENDOR_LIBRARY_FILENAMES"], str(r.cached_nvidia_egl_manifest()))
            self.assertNotIn("__GL_MaxFramesAllowed", env3)
            self.assertNotIn("VK_DRIVER_FILES", env3)
            self.assertEqual(env3["MANGOHUD"], "1")
            self.assertEqual(env3["MANGOHUD_CONFIG"], "fps_limit=60,no_display")

    def test_ensure_nvidia_vulkan_manifest_copies_inactive_and_synthesizes_fallback(self):
        fake_cache = self.root / "vk_cache"
        inactive_path = self.root / "nvidia_icd.json_inactive"
        inactive_path.write_text(
            '{\n    "file_format_version": "1.0.1",\n    "ICD": {"library_path": "libGLX_nvidia.so.0", "api_version": "1.4.357"}\n}\n',
            encoding="utf-8",
        )
        nv_inactive = r.VulkanICD(inactive_path, "libGLX_nvidia.so.0", "1.4.357", "nvidia", False)
        with patch.object(r, "CACHE_DIR", fake_cache), \
             patch.object(r, "vulkan_icds", return_value=()), \
             patch.object(r, "inactive_vulkan_icds", return_value=(nv_inactive,)):
            out = r.ensure_nvidia_vulkan_manifest()
            self.assertEqual(out, fake_cache / "vulkan" / "nvidia_icd.json")
            doc = json.loads(out.read_text(encoding="utf-8"))
            self.assertEqual(doc["ICD"]["library_path"], "libGLX_nvidia.so.0")

        fake_cache_2 = self.root / "vk_cache2"
        with patch.object(r, "CACHE_DIR", fake_cache_2), \
             patch.object(r, "vulkan_icds", return_value=()), \
             patch.object(r, "inactive_vulkan_icds", return_value=()), \
             patch.object(r, "nvidia_vulkan_library_present", return_value=True):
            out2 = r.ensure_nvidia_vulkan_manifest()
            self.assertEqual(out2, fake_cache_2 / "vulkan" / "nvidia_icd.json")
            doc2 = json.loads(out2.read_text(encoding="utf-8"))
            self.assertEqual(doc2["ICD"]["library_path"], "libGLX_nvidia.so.0")


    def test_ensure_nvidia_egl_manifest_copies_inactive_and_synthesizes_fallback(self):
        fake_cache = self.root / "cache"
        inactive = self.root / "10_nvidia.json_inactive"
        inactive.write_text(
            "{\n    \"file_format_version\": \"1.0.0\",\n    \"ICD\": {\"library_path\": \"libEGL_nvidia.so.0\"}\n}\n",
            encoding="utf-8",
        )
        with patch.object(r, "CACHE_DIR", fake_cache), \
             patch.object(r, "find_nvidia_egl_manifest", return_value=None), \
             patch.object(r, "inactive_egl_vendors", return_value=(inactive,)):
            out = r.ensure_nvidia_egl_manifest()
            self.assertEqual(out, fake_cache / "glvnd" / "10_nvidia.json")
            doc = json.loads(out.read_text(encoding="utf-8"))
            self.assertEqual(doc["ICD"]["library_path"], "libEGL_nvidia.so.0")

        fake_cache_2 = self.root / "cache2"
        with patch.object(r, "CACHE_DIR", fake_cache_2), \
             patch.object(r, "find_nvidia_egl_manifest", return_value=None), \
             patch.object(r, "inactive_egl_vendors", return_value=()), \
             patch.object(r, "nvidia_egl_library_present", return_value=True):
            out2 = r.ensure_nvidia_egl_manifest()
            self.assertEqual(out2, fake_cache_2 / "glvnd" / "10_nvidia.json")
            doc2 = json.loads(out2.read_text(encoding="utf-8"))
            self.assertEqual(doc2["ICD"]["library_path"], "libEGL_nvidia.so.0")


class ProtonWineAndPurityTests(unittest.TestCase):
    def setUp(self):
        td = tempfile.TemporaryDirectory(prefix="mr-verify-proton-")
        self.addCleanup(td.cleanup)
        self.root = Path(td.name)
        (self.root / "profiles").mkdir()
        (self.root / "game.exe").write_bytes(b"MZ")
        (self.root / "profiles" / "p.toml").write_text(
            f'[paths]\ngame_dir = {json.dumps(str(self.root))}\nexecutable = "game.exe"\n',
            encoding="utf-8",
        )
        self.mgr = r.ProfileManager(self.root)

        # Fake GE-Proton11-6-x86_64 build with winewayland.drv
        self.proton_dir = self.root / "compat" / "GE-Proton11-6-x86_64"
        (self.proton_dir / "files" / "bin").mkdir(parents=True)
        (self.proton_dir / "files" / "lib64" / "wine" / "x86_64-windows").mkdir(parents=True)
        (self.proton_dir / "proton").write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        (self.proton_dir / "proton").chmod(0o755)
        (self.proton_dir / "files" / "bin" / "wine").write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        (self.proton_dir / "files" / "bin" / "wineserver").write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        (self.proton_dir / "files" / "lib64" / "wine" / "x86_64-windows" / "winewayland.drv").write_bytes(b"drv")
        self.build = r.ProtonBuild.from_dir(self.proton_dir)
        assert self.build is not None

    def test_direct_proton_env_pipeline_validate_and_config_patcher(self):
        prof = self.mgr.load(
            "p",
            overrides={
                "runtime": {
                    "type": "proton",
                    "wine": {
                        "prefix_dir": "compatdata",
                        "dxvk_config": "dxgi.maxFrameRate = 120",
                        "sync_mode": "fsync",
                    },
                    "umu": {"use_umu": "auto", "proton": "GE-Proton11-6", "game_id": "umu-753640"},
                },
                "performance": {"fps_limit": 60, "gamemode": False},
                "runner": {"use_systemd_scope": False},
                "audio": {"quantum": 0, "rate": 0},
                "config_patches": [
                    {"file": "AppData/Local/Game/opts.json", "format": "json", "set": {"User": "{user}"}}
                ],
            },
            use_cache=False,
        )
        paths = r.resolve_paths(prof)
        fake_cache = self.root / "cache_never_created"

        with patch.object(r, "CACHE_DIR", fake_cache), \
             patch.object(r, "discover_proton_builds", return_value=(self.build,)), \
             patch.object(r, "have", side_effect=lambda b: b != "umu-run"), \
             patch.object(r, "gpus", return_value=()), \
             patch.object(r, "run_cmd") as mock_cmd:
            envb = r.EnvironmentBuilder(prof, paths, dry_run=False, config_root=self.root)
            envb.env["WAYLAND_DISPLAY"] = "wayland-1"
            env = envb.build(under_gamescope=False)

            # Strictly side-effect-free EnvironmentBuilder
            mock_cmd.assert_not_called()
            self.assertFalse(fake_cache.exists())
            self.assertFalse(paths.prefix_dir.exists())

            # Direct Proton contract
            self.assertFalse(envb.use_umu)
            self.assertIs(envb.proton_build, self.build)
            self.assertNotIn("WINEPREFIX", env)
            self.assertEqual(env["STEAM_COMPAT_DATA_PATH"], str(paths.prefix_dir))
            self.assertTrue(env["STEAM_COMPAT_CLIENT_INSTALL_PATH"])
            self.assertEqual(env["STEAM_COMPAT_INSTALL_PATH"], str(paths.root))
            self.assertEqual(env["SteamAppId"], "753640")
            self.assertEqual(env["PROTON_NO_NTSYNC"], "1")
            self.assertEqual(env["PROTON_NO_FSYNC"], "0")
            self.assertEqual(env["PROTON_NO_ESYNC"], "1")
            self.assertEqual(env["PROTON_DXVK_D3D8"], "1")
            self.assertEqual(env["DXVK_CONFIG"], "dxgi.maxFrameRate = 120")
            self.assertNotIn("DXVK_FRAME_RATE", env)  # suppressed by DXVK_CONFIG maxFrameRate
            self.assertEqual(env["VKD3D_FRAME_RATE"], "60")
            self.assertNotIn("PIPEWIRE_LATENCY", env)
            self.assertNotIn("PIPEWIRE_RATE", env)

            argv, _ = r.PipelineBuilder(prof, paths, []).build(
                under_gamescope=False,
                proton_build=envb.proton_build,
                use_umu=envb.use_umu,
            )
            self.assertEqual(argv[:2], [str(self.build.proton_script), "waitforexitandrun"])

            # ConfigPatcher targets pfx/drive_c/users/steamuser for direct Proton
            r.ConfigPatcher.apply(prof, paths, env=env, under_gamescope=False, use_umu=False, dry_run=False)
            patched = paths.prefix_dir / "pfx" / "drive_c" / "users" / "steamuser" / "AppData" / "Local" / "Game" / "opts.json"
            self.assertTrue(patched.is_file())
            self.assertEqual(json.loads(patched.read_text(encoding="utf-8"))["User"], "steamuser")

        # validate() accepts direct Proton without umu-run
        (self.root / "profiles" / "p_direct.toml").write_text(
            f'[paths]\ngame_dir = {json.dumps(str(self.root))}\nexecutable = "game.exe"\n'
            '[runtime]\ntype = "proton"\n[runtime.umu]\nuse_umu = "auto"\nproton = "GE-Proton"\n',
            encoding="utf-8",
        )
        with patch.object(r, "discover_proton_builds", return_value=(self.build,)), \
             patch.object(r.shutil, "which", side_effect=lambda b: None if b == "umu-run" else shutil.which(b)):
            with redirect_stdout(io.StringIO()):
                rc = r.validate(self.mgr, ["p_direct"], as_json=True)
            self.assertEqual(rc, 0)

    def test_sync_ntsync_leaves_proton_fsync_fallback_open(self):
        prof = self.mgr.load(
            "p",
            overrides={"runtime": {"type": "proton", "wine": {"sync_mode": "ntsync"}}},
            use_cache=False,
        )
        with patch.object(r, "discover_proton_builds", return_value=(self.build,)), \
             patch.object(r, "have", return_value=False), \
             patch.object(r, "ntsync_available", return_value=True), \
             patch.object(r, "gpus", return_value=()):
            envb = r.EnvironmentBuilder(prof, r.resolve_paths(prof), dry_run=True)
            env = envb.build(under_gamescope=False)
            self.assertEqual(env["WINENTSYNC"], "1")
            self.assertEqual(env["PROTON_USE_NTSYNC"], "1")
            self.assertNotIn("PROTON_NO_FSYNC", env)
            self.assertNotIn("PROTON_NO_ESYNC", env)

    def test_prefix_utf16_regedit_desktop_isolation_and_fs_guard(self):
        pfx = r.WinePrefix(self.root / "winepfx")
        docs = pfx.drive_c / "users" / "tester" / "Documents"
        docs.parent.mkdir(parents=True)
        ext_docs = self.root / "fake_home_docs"
        ext_docs.mkdir()
        docs.symlink_to(ext_docs, target_is_directory=True)
        pfx.configure_desktop_integration("isolated")
        self.assertFalse(docs.is_symlink())
        self.assertTrue(docs.is_dir())

        captured_reg: list[bytes] = []

        def fake_run(argv, **_kw):
            if len(argv) >= 4 and argv[1] == "regedit":
                captured_reg.append(Path(argv[3]).read_bytes())
            return r.Ran(0, "", "")

        with patch.object(r, "RUNTIME_DIR", self.root / "rt"), \
             patch.object(r, "run_cmd", side_effect=fake_run):
            ok = pfx._apply_reg_batch(
                [(r"HKEY_CURRENT_USER\Software\Wine\Fonts", "LogPixels", "dword:00000090")],
                {},
            )
        self.assertTrue(ok)
        self.assertEqual(len(captured_reg), 1)
        decoded = captured_reg[0].decode("utf-16")
        self.assertTrue(decoded.startswith("Windows Registry Editor Version 5.00\r\n"))
        self.assertIn('"LogPixels"=dword:00000090', decoded)

        # check_prefix_location rejects exfat
        tbl = r.MountTable()
        tbl._by_target = {str(self.root): r.MountEntry(1, 0, "0:1", "/", self.root, "", "exfat", "/dev/sdx1", "")}
        with patch.object(r, "mount_table", return_value=tbl), self.assertRaises(r.ConfigError):
            r.check_prefix_location(self.root / "new_pfx")

    def test_pcores_reads_cpu_core_sysfs_first(self):
        with patch.object(r.os, "sched_getaffinity", return_value=set(range(20))), \
             patch.object(r, "read_first_line", side_effect=lambda p: "0-11" if p == "/sys/devices/cpu_core/cpus" else ""):
            self.assertEqual(r.parse_affinity("pcores"), list(range(12)))

    def test_scaffolder_proton_and_install_desktop_auto_dgpu(self):
        win_dir = self.root / "MyIndieGame"
        win_dir.mkdir()
        (win_dir / "MyIndieGame.exe").write_bytes(b"MZ" + b"\0" * 1024)
        with patch.object(r, "discover_proton_builds", return_value=(self.build,)), \
             patch.object(r, "XDG_DATA_HOME", self.root / "xdg_data"), \
             patch.object(r, "have", side_effect=lambda b: False):
            out = r.Scaffolder.scaffold(
                self.mgr, win_dir, pid="myindie", name=None, preset=None,
                out=None, overwrite=True, install=True,
            )
            txt = out.read_text(encoding="utf-8")
            self.assertIn('extends = "base_proton"', txt)
            self.assertIn('type = "proton"', txt)
            desktop = self.root / "xdg_data" / "applications" / "master-runner-myindie.desktop"
            self.assertIn("PrefersNonDefaultGPU=true", desktop.read_text(encoding="utf-8"))


class RunnerShimCVerification(unittest.TestCase):
    @unittest.skipUnless(shutil.which("gcc"), "gcc required")
    def test_shim_dlopen_mono_wine_exclusion_scoping_and_threading(self):
        with tempfile.TemporaryDirectory(prefix="mr-verify-shim-") as tmp:
            td = Path(tmp)
            shim_so = td / "runner_shim.so"
            subprocess.run(
                ["gcc", "-O3", "-fPIC", "-shared", "-Wall", "-Wextra", "-Werror",
                 str(SHIM_SRC), "-o", str(shim_so), "-ldl"],
                check=True,
            )

            # Build fake libmono shared object exporting mono_jit_init_version
            mono_c = td / "libfake_mono.c"
            mono_so = td / "libfake_mono.so"
            mono_c.write_text("void mono_jit_init_version(void) {}\n", encoding="utf-8")
            subprocess.run(["gcc", "-O2", "-fPIC", "-shared", str(mono_c), "-o", str(mono_so)], check=True)

            # Build C harness testing dlopen mono activation, dlerror cleanliness, scoping, and 4-thread fstat perf
            harness_c = td / "harness.c"
            harness_bin = td / "native_game"
            harness_c.write_text(r'''
#define _GNU_SOURCE
#include <dlfcn.h>
#include <fcntl.h>
#include <pthread.h>
#include <stdio.h>
#include <stdlib.h>
#include <sys/stat.h>
#include <unistd.h>

static int g_perf_fd = -1;
static void *worker(void *arg) {
    (void)arg;
    struct stat st;
    for (int i = 0; i < 20000; i++) {
        fstat(g_perf_fd, &st);
    }
    return NULL;
}

int main(int argc, char **argv) {
    /* argv: 1=game_pak 2=prefix_pak 3=outside_pak 4=game_sav 5=mono_so */
    int f_gpak = openat(AT_FDCWD, argv[1], O_RDWR);
    int f_gpak2 = openat(AT_FDCWD, argv[1], O_RDWR);
    int f_ppak = open(argv[2], O_RDWR);
    int f_opak = open(argv[3], O_RDWR);
    int f_sav  = open(argv[4], O_RDWR);

    struct stat before1, before2;
    fstat(f_gpak, &before1);
    fstat(f_gpak2, &before2);

    /* Multi-threaded fstat before Mono load (tests lock-free hot path) */
    g_perf_fd = f_gpak;
    pthread_t th[4];
    for (int i = 0; i < 4; i++) pthread_create(&th[i], NULL, worker, NULL);
    for (int i = 0; i < 4; i++) pthread_join(th[i], NULL);

    void *h = dlopen(argv[5], RTLD_LAZY);
    const char *dlerr = dlerror();

    struct stat after1, after2;
    struct statx sx1 = {0}, sx2 = {0}, sxp = {0};
    fstat(f_gpak, &after1);
    fstat(f_gpak2, &after2);
    statx(f_gpak, "", AT_EMPTY_PATH, STATX_INO, &sx1);
    statx(f_gpak2, "", AT_EMPTY_PATH, STATX_INO, &sx2);
    statx(AT_FDCWD, argv[1], 0, STATX_INO, &sxp);

    printf("gpak_ro=%d ppak_rw=%d opak_rw=%d sav_rw=%d pre_same=%d post_diff=%d sx_diff=%d path_same=%d dlok=%d dlerr_null=%d\n",
           (fcntl(f_gpak, F_GETFL) & O_ACCMODE) == O_RDONLY,
           (fcntl(f_ppak, F_GETFL) & O_ACCMODE) == O_RDWR,
           (fcntl(f_opak, F_GETFL) & O_ACCMODE) == O_RDWR,
           (fcntl(f_sav,  F_GETFL) & O_ACCMODE) == O_RDWR,
           before1.st_ino == before2.st_ino,
           after1.st_ino != after2.st_ino,
           sx1.stx_ino != sx2.stx_ino,
           sxp.stx_ino == (unsigned long long)before1.st_ino,
           h != NULL,
           dlerr == NULL);
    return 0;
}
''', encoding="utf-8")
            subprocess.run(["gcc", "-O2", "-pthread", str(harness_c), "-o", str(harness_bin), "-ldl"], check=True)

            game_root = td / "game_root"
            prefix_dir = game_root / "prefix"
            outside_dir = td / "outside"
            prefix_dir.mkdir(parents=True)
            outside_dir.mkdir(parents=True)
            gpak = game_root / "data.pak"
            ppak = prefix_dir / "inner.pak"
            opak = outside_dir / "ext.pak"
            gsav = game_root / "save.sav"
            for f in (gpak, ppak, opak, gsav):
                f.write_bytes(b"payload")

            env = dict(
                os.environ,
                LD_PRELOAD=str(shim_so),
                MASTER_RUNNER_SHIM_MONO_INODES="1",
                MASTER_RUNNER_SHIM_READONLY_ASSETS="1",
                MASTER_RUNNER_GAME_ROOT=str(game_root),
                MASTER_RUNNER_PREFIX_DIR=str(prefix_dir),
            )
            t0 = time.monotonic()
            out = subprocess.check_output(
                [str(harness_bin), str(gpak), str(ppak), str(opak), str(gsav), str(mono_so)],
                env=env,
                text=True,
            ).strip()
            elapsed = time.monotonic() - t0
            kv = dict(tok.split("=", 1) for tok in out.split())
            self.assertEqual(kv["gpak_ro"], "1", out)
            self.assertEqual(kv["ppak_rw"], "1", out)
            self.assertEqual(kv["opak_rw"], "1", out)
            self.assertEqual(kv["sav_rw"], "1", out)
            self.assertEqual(kv["pre_same"], "1", out)
            self.assertEqual(kv["post_diff"], "1", out)
            self.assertEqual(kv["sx_diff"], "1", out)
            self.assertEqual(kv["path_same"], "1", out)
            self.assertEqual(kv["dlok"], "1", out)
            self.assertEqual(kv["dlerr_null"], "1", out)
            self.assertLess(elapsed, 2.0, f"80k multithreaded fstat took {elapsed:.2f}s")

            # Verify wine64 skips Mono inode rewriting even with MONO_PATH set, while keeping asset protection
            wine64_link = td / "wine64"
            wine64_link.symlink_to(harness_bin)
            out_wine = subprocess.check_output(
                [str(wine64_link), str(gpak), str(ppak), str(opak), str(gsav), str(mono_so)],
                env={**env, "MONO_PATH": "/tmp"},
                text=True,
            ).strip()
            kv_w = dict(tok.split("=", 1) for tok in out_wine.split())
            self.assertEqual(kv_w["gpak_ro"], "1", out_wine)
            self.assertEqual(kv_w["ppak_rw"], "1", out_wine)
            self.assertEqual(kv_w["pre_same"], "1", out_wine)
            self.assertEqual(kv_w["post_diff"], "0", out_wine)
            self.assertEqual(kv_w["sx_diff"], "0", out_wine)


if __name__ == "__main__":
    unittest.main(verbosity=2)
