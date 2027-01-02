"""Unit tests for passive hardware discovery and scoped Vulkan ICD staging."""

import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import dusky_hardware as hw


def _create_pci_device(
    pci_root: Path,
    bdf: str,
    *,
    pci_class: str = "0x030000",
    vendor: str,
    device: str,
    driver: str,
    boot_vga: str = "0",
    runtime_status: str = "active",
    label: str = "",
) -> Path:
    dev = pci_root / bdf
    (dev / "power").mkdir(parents=True)
    (dev / "class").write_text(pci_class + "\n", encoding="utf-8")
    (dev / "vendor").write_text(vendor + "\n", encoding="utf-8")
    (dev / "device").write_text(device + "\n", encoding="utf-8")
    (dev / "boot_vga").write_text(boot_vga + "\n", encoding="utf-8")
    (dev / "power/runtime_status").write_text(runtime_status + "\n", encoding="utf-8")
    if label:
        (dev / "label").write_text(label + "\n", encoding="utf-8")
    if driver:
        drv_dir = pci_root.parent / "drivers" / driver
        drv_dir.mkdir(parents=True, exist_ok=True)
        os.symlink(drv_dir, dev / "driver")
    return dev


class HardwareDiscoveryTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="test_hw_")
        self.root = Path(self._tmp.name)
        self.pci_dir = self.root / "sys/bus/pci/devices"
        self.drm_dir = self.root / "sys/class/drm"
        self.icd_dir = self.root / "usr/share/vulkan/icd.d"
        self.loader = self.root / "usr/lib/libvulkan.so.1"
        self.pci_ids = self.root / "usr/share/hwdata/pci.ids"
        self.runtime_dir = self.root / "run/dusky_enhance"

        for d in (self.pci_dir, self.drm_dir, self.icd_dir, self.loader.parent, self.pci_ids.parent):
            d.mkdir(parents=True, exist_ok=True)
        self.loader.write_bytes(b"fake")
        self.pci_ids.write_text(
            "10de  NVIDIA Corporation\n"
            "\t25a0  GA107M [GeForce RTX 3050 Ti Mobile]\n"
            "\t2684  AD102 [GeForce RTX 4090]\n"
            "8086  Intel Corporation\n"
            "\t46a6  Alder Lake-P GT2 [Iris Xe Graphics]\n",
            encoding="utf-8",
        )
        hw.lookup_pci_ids.cache_clear()

    def tearDown(self) -> None:
        hw.lookup_pci_ids.cache_clear()
        self._tmp.cleanup()

    def _patch_sysfs(self):
        return mock.patch.multiple(
            hw,
            PCI_DEVICES_DIR=self.pci_dir,
            DRM_CLASS_DIR=self.drm_dir,
            PCI_IDS_PATHS=(self.pci_ids,),
            VULKAN_LOADER_CANDIDATES=(self.loader,),
            DEFAULT_ICD_DIRS=(self.icd_dir,),
        )

    def _setup_hybrid_laptop(self) -> None:
        igpu_dev = _create_pci_device(
            self.pci_dir,
            "0000:00:02.0",
            vendor="0x8086",
            device="0x46a6",
            driver="i915",
            boot_vga="1",
            runtime_status="active",
        )
        dgpu_dev = _create_pci_device(
            self.pci_dir,
            "0000:01:00.0",
            pci_class="0x030200",
            vendor="0x10de",
            device="0x25a0",
            driver="nvidia",
            boot_vga="0",
            runtime_status="suspended",
        )
        (self.drm_dir / "card0").mkdir()
        os.symlink(igpu_dev, self.drm_dir / "card0/device")
        (self.drm_dir / "card0-eDP-1").mkdir()
        (self.drm_dir / "card0-eDP-1/status").write_text("connected\n", encoding="utf-8")
        (self.drm_dir / "card1").mkdir()
        os.symlink(dgpu_dev, self.drm_dir / "card1/device")

        (self.icd_dir / "intel_icd.json").write_text(
            json.dumps({"file_format_version": "1.0.0", "ICD": {"library_path": "/usr/lib/libvulkan_intel.so"}}),
            encoding="utf-8",
        )
        (self.icd_dir / "nvidia_icd.json_inactive").write_text(
            json.dumps({"file_format_version": "1.0.0", "ICD": {"library_path": "../lib/libGLX_nvidia.so.0"}}),
            encoding="utf-8",
        )
        (self.icd_dir / "lvp_icd.json").write_text(
            json.dumps({"file_format_version": "1.0.0", "ICD": {"library_path": "/usr/lib/libvulkan_lvp.so"}}),
            encoding="utf-8",
        )

    def test_inactive_icd_discovery_and_dgpu_first_auto_ranking(self) -> None:
        self._setup_hybrid_laptop()
        env = {"XDG_DATA_HOME": str(self.root / "empty_share")}
        with self._patch_sysfs():
            gpus = hw.detect_gpus(environ=env)
            self.assertEqual(len(gpus), 2)
            # dGPU ranks first even with inactive ICD and D3 suspended status.
            self.assertEqual(gpus[0]["pci_id"], "0000:01:00.0")
            self.assertTrue(gpus[0]["vulkan_capable"])
            self.assertEqual(gpus[0]["icd_state"], "inactive")
            self.assertEqual(gpus[0]["runtime_status"], "suspended")
            self.assertFalse(gpus[0]["awake"])

            self.assertEqual(gpus[1]["pci_id"], "0000:00:02.0")
            self.assertEqual(gpus[1]["device_type"], "igpu")
            self.assertEqual(gpus[1]["icd_state"], "active")
            self.assertEqual(gpus[1]["connected_outputs"], 1)

            eff, target, icds, reason = hw.resolve_worker_target({"backend": "auto", "gpu_device": "auto"}, gpus=gpus, environ=env)
            self.assertEqual(eff, "gpu")
            self.assertIsNotNone(target)
            assert target is not None
            self.assertEqual(target["pci_id"], "0000:01:00.0")
            self.assertTrue(icds[0].endswith("nvidia_icd.json_inactive"))
            self.assertIn("inactive", reason)

    def test_stage_inactive_icd_resolves_relative_library_path(self) -> None:
        self._setup_hybrid_laptop()
        inactive_path = self.icd_dir / "nvidia_icd.json_inactive"
        vk_env, created = hw.prepare_vk_driver_files([str(inactive_path)], self.runtime_dir, "gen_1_99")
        self.assertIsNotNone(vk_env)
        assert vk_env is not None
        self.assertEqual(len(created), 1)
        staged = created[0]
        self.assertTrue(staged.name.endswith(".json"))
        self.assertEqual(vk_env, str(staged))
        data = json.loads(staged.read_text(encoding="utf-8"))
        expected_lib = str((inactive_path.resolve().parent / "../lib/libGLX_nvidia.so.0").resolve())
        self.assertEqual(data["ICD"]["library_path"], expected_lib)
        # System ICD untouched
        self.assertTrue(inactive_path.is_file())
        self.assertFalse((self.icd_dir / "nvidia_icd.json").exists())

        hw.cleanup_vk_driver_dir(self.runtime_dir)
        self.assertFalse(staged.exists())

    def test_pinning_igpu_cpu_and_short_bdf(self) -> None:
        self._setup_hybrid_laptop()
        env = {"XDG_DATA_HOME": str(self.root / "empty_share")}
        with self._patch_sysfs():
            gpus = hw.detect_gpus(environ=env)

            eff, target, icds, _ = hw.resolve_worker_target({"backend": "gpu", "gpu_device": "igpu"}, gpus=gpus, environ=env)
            self.assertEqual(eff, "gpu")
            assert target is not None
            self.assertEqual(target["pci_id"], "0000:00:02.0")
            self.assertTrue(icds[0].endswith("intel_icd.json"))

            eff_bdf, target_bdf, _, _ = hw.resolve_worker_target({"backend": "gpu", "gpu_device": "01:00.0"}, gpus=gpus, environ=env)
            self.assertEqual(eff_bdf, "gpu")
            assert target_bdf is not None
            self.assertEqual(target_bdf["pci_id"], "0000:01:00.0")

            eff_cpu, target_cpu, icds_cpu, _ = hw.resolve_worker_target({"backend": "cpu", "gpu_device": "01:00.0"}, gpus=gpus, environ=env)
            self.assertEqual(eff_cpu, "cpu")
            self.assertIsNone(target_cpu)
            self.assertEqual(icds_cpu, [])

            # Passive power status reads only dGPU without waking
            pwr = hw.gpu_runtime_status()
            self.assertEqual(pwr, {"0000:01:00.0": "suspended"})

    def test_same_vendor_multi_gpu_ordinals(self) -> None:
        _create_pci_device(
            self.pci_dir,
            "0000:01:00.0",
            vendor="0x10de",
            device="0x25a0",
            driver="nvidia",
            runtime_status="active",
        )
        _create_pci_device(
            self.pci_dir,
            "0000:06:00.0",
            vendor="0x10de",
            device="0x2684",
            driver="nvidia",
            runtime_status="active",
        )
        (self.icd_dir / "nvidia_icd.json").write_text(
            json.dumps({"file_format_version": "1.0.0", "ICD": {"library_path": "libGLX_nvidia.so.0"}}),
            encoding="utf-8",
        )
        env = {"XDG_DATA_HOME": str(self.root / "empty_share")}
        with self._patch_sysfs():
            gpus = hw.detect_gpus(environ=env)
            self.assertEqual(len(gpus), 2)
            self.assertTrue(hw.is_same_vendor_multi_gpu(gpus, gpus[0]))
            by_bdf = {g["pci_id"]: g for g in gpus}
            self.assertEqual(hw.same_vendor_ordinal(gpus, by_bdf["0000:01:00.0"]), 0)
            self.assertEqual(hw.same_vendor_ordinal(gpus, by_bdf["0000:06:00.0"]), 1)


if __name__ == "__main__":
    unittest.main()
