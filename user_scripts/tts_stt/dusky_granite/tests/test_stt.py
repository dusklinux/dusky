"""Regression tests for Dusky Granite STT: passive hardware discovery, installer,
stdlib capture/ffmpeg, NDJSON worker IPC, 30s warm grace eviction, and trigger."""

import contextlib
import hashlib
import io
import importlib.util
import json
import os
import socket
import struct
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))


def load(name: str, filename: str):
    spec = importlib.util.spec_from_file_location(name, ROOT / filename)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


import dusky_hardware as hardware

installer = load("stt_installer", "dusky_installer.py")
trigger = load("stt_trigger", "dusky_trigger.py")
main = load("stt_main", "dusky_main.py")


class HardwareTests(unittest.TestCase):
    def _make_pci_dev(
        self,
        base: Path,
        pci_id: str,
        pci_class: str,
        vendor: str,
        device: str,
        driver: str,
        boot_vga: str,
        runtime_status: str,
    ) -> None:
        dev = base / pci_id
        (dev / "power").mkdir(parents=True)
        (dev / "class").write_text(pci_class + "\n", encoding="utf-8")
        (dev / "vendor").write_text(vendor + "\n", encoding="utf-8")
        (dev / "device").write_text(device + "\n", encoding="utf-8")
        (dev / "boot_vga").write_text(boot_vga + "\n", encoding="utf-8")
        (dev / "power/runtime_status").write_text(runtime_status + "\n", encoding="utf-8")
        drv_target = base.parent / "drivers" / driver
        drv_target.mkdir(parents=True, exist_ok=True)
        (dev / "driver").symlink_to(drv_target)

    def _make_drm_card(
        self,
        pci_dir: Path,
        drm_dir: Path,
        pci_id: str,
        card_name: str,
        connectors: list[tuple[str, str]],
    ) -> None:
        card = drm_dir / card_name
        card.mkdir(parents=True, exist_ok=True)
        (card / "device").symlink_to(pci_dir / pci_id)
        for conn_name, status in connectors:
            cdir = drm_dir / f"{card_name}-{conn_name}"
            cdir.mkdir(parents=True, exist_ok=True)
            (cdir / "status").write_text(status + "\n", encoding="utf-8")

    def test_passive_active_gpu_selection_and_icd_scoping(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            pci_dir = root / "pci"
            drm_dir = root / "drm"
            icd_dir = root / "icd.d"
            dri_dir = root / "dev_dri"
            pci_dir.mkdir()
            drm_dir.mkdir()
            icd_dir.mkdir()
            dri_dir.mkdir()
            loader = root / "libvulkan.so.1"
            loader.write_bytes(b"")
            ids_file = root / "pci.ids"
            ids_file.write_text(
                "8086  Intel Corporation\n"
                "\t46a6  Alder Lake-P GT2 [Iris Xe Graphics]\n"
                "10de  NVIDIA Corporation\n"
                "\t25a0  GA107M [GeForce RTX 3050 Ti Mobile]\n",
                encoding="utf-8",
            )

            self._make_pci_dev(
                pci_dir, "0000:00:02.0", "0x030000", "0x8086", "0x46a6", "i915", "1", "active"
            )
            self._make_pci_dev(
                pci_dir, "0000:01:00.0", "0x030000", "0x10de", "0x25a0", "nvidia", "0", "suspended"
            )
            self._make_pci_dev(
                pci_dir, "0000:02:00.0", "0x030000", "0x1a03", "0x2000", "ast", "0", "active"
            )
            self._make_pci_dev(
                pci_dir, "0000:03:00.0", "0x030000", "0x1002", "0x73bf", "vfio-pci", "0", "active"
            )
            self._make_pci_dev(
                pci_dir, "0000:00:1f.3", "0x040300", "0x8086", "0x51c8", "snd_hda_intel", "0", "active"
            )
            self._make_drm_card(pci_dir, drm_dir, "0000:00:02.0", "card0", [("eDP-1", "connected")])
            self._make_drm_card(pci_dir, drm_dir, "0000:01:00.0", "card1", [("HDMI-A-1", "connected")])
            card0_dev = dri_dir / "card0"
            card0_dev.write_bytes(b"")
            (icd_dir / "intel_icd.json").write_text(
                json.dumps({"ICD": {"library_path": "/usr/lib/libvulkan_intel.so"}}), encoding="utf-8"
            )
            (icd_dir / "intel_icd.i686.json").write_text(
                json.dumps({"ICD": {"library_path": "/usr/lib32/libvulkan_intel.so"}}), encoding="utf-8"
            )
            (icd_dir / "nvidia_icd.json").write_text(
                json.dumps({"ICD": {"library_path": "libGLX_nvidia.so.0"}}), encoding="utf-8"
            )
            (icd_dir / "lvp_icd.json").write_text(
                json.dumps({"ICD": {"library_path": "/usr/lib/libvulkan_lvp.so"}}), encoding="utf-8"
            )

            hardware.lookup_pci_ids.cache_clear()
            with (
                patch.object(hardware, "PCI_DEVICES_DIR", pci_dir),
                patch.object(hardware, "DRM_CLASS_DIR", drm_dir),
                patch.object(hardware, "PCI_IDS_PATHS", (ids_file,)),
                patch.object(hardware, "VULKAN_LOADER_CANDIDATES", (loader,)),
                patch.object(hardware, "DEFAULT_ICD_DIRS", (icd_dir,)),
                patch.dict(
                    os.environ,
                    {
                        "AQ_DRM_DEVICES": str(card0_dev),
                        "VK_DRIVER_FILES": "",
                        "VK_ICD_FILENAMES": "",
                        "XDG_DATA_HOME": str(root / "nodata"),
                    },
                ),
            ):
                icds = hardware.vulkan_icds()
                self.assertEqual([i["vendor"] for i in icds], ["intel", "nvidia"])

                gpus = hardware.detect_gpus()
                # Suspended NVIDIA must stay behind awake compositor Intel; BMC ast & vfio-pci stay last.
                self.assertEqual(
                    [g["pci_id"] for g in gpus[:2]],
                    ["0000:00:02.0", "0000:01:00.0"],
                )
                by_id = {g["pci_id"]: g for g in gpus}
                intel, nvidia = gpus[0], gpus[1]
                bmc, vfio = by_id["0000:02:00.0"], by_id["0000:03:00.0"]
                self.assertTrue(intel["compositor_primary"])
                self.assertEqual(intel["connected_outputs"], 1)
                self.assertIn("Iris Xe", intel["device_name"])
                # Never probe connectors on a suspended GPU.
                self.assertEqual(nvidia["connected_outputs"], 0)
                self.assertFalse(bmc["vulkan_capable"])
                self.assertFalse(vfio["vulkan_capable"])

                eff, target, vk_files, _ = hardware.resolve_worker_target({"backend": "auto", "gpu_device": "auto"}, gpus)
                self.assertEqual(eff, "gpu")
                self.assertEqual(target["pci_id"], "0000:00:02.0")
                self.assertEqual(vk_files, str(icd_dir / "intel_icd.json"))

                # Explicit dGPU pin resolves short BDF & vendor ICD cleanly.
                eff_pin, target_pin, vk_pin, _ = hardware.resolve_worker_target(
                    {"backend": "gpu", "gpu_device": "01:00.0"}, gpus
                )
                self.assertEqual(eff_pin, "gpu")
                self.assertEqual(target_pin["pci_id"], "0000:01:00.0")
                self.assertEqual(vk_pin, str(icd_dir / "nvidia_icd.json"))

    def test_desktop_active_display_dgpu_beats_idle_igpu(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            pci_dir = root / "pci"
            drm_dir = root / "drm"
            icd_dir = root / "icd.d"
            pci_dir.mkdir()
            drm_dir.mkdir()
            icd_dir.mkdir()
            loader = root / "libvulkan.so.1"
            loader.write_bytes(b"")

            self._make_pci_dev(
                pci_dir, "0000:00:02.0", "0x030000", "0x8086", "0x46a6", "i915", "1", "unsupported"
            )
            self._make_pci_dev(
                pci_dir, "0000:01:00.0", "0x030000", "0x10de", "0x25a0", "nvidia", "0", "active"
            )
            self._make_drm_card(pci_dir, drm_dir, "0000:00:02.0", "card0", [("eDP-1", "disconnected")])
            self._make_drm_card(pci_dir, drm_dir, "0000:01:00.0", "card1", [("DP-1", "connected")])
            (icd_dir / "intel_icd.json").write_text(
                json.dumps({"ICD": {"library_path": "/usr/lib/libvulkan_intel.so"}}), encoding="utf-8"
            )
            (icd_dir / "nvidia_icd.json").write_text(
                json.dumps({"ICD": {"library_path": "libGLX_nvidia.so.0"}}), encoding="utf-8"
            )
            with (
                patch.object(hardware, "PCI_DEVICES_DIR", pci_dir),
                patch.object(hardware, "DRM_CLASS_DIR", drm_dir),
                patch.object(hardware, "PCI_IDS_PATHS", ()),
                patch.object(hardware, "VULKAN_LOADER_CANDIDATES", (loader,)),
                patch.object(hardware, "DEFAULT_ICD_DIRS", (icd_dir,)),
                patch.dict(os.environ, {"AQ_DRM_DEVICES": "", "VK_DRIVER_FILES": "", "VK_ICD_FILENAMES": ""}),
            ):
                top, _reason = hardware.select_active_gpu()
                self.assertIsNotNone(top)
                self.assertEqual(top["pci_id"], "0000:01:00.0")

    def test_software_only_icd_recommends_cpu(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            pci_dir = root / "pci"
            icd_dir = root / "icd.d"
            pci_dir.mkdir()
            icd_dir.mkdir()
            loader = root / "libvulkan.so.1"
            loader.write_bytes(b"")
            self._make_pci_dev(
                pci_dir, "0000:00:02.0", "0x030000", "0x8086", "0x46a6", "i915", "1", "active"
            )
            (icd_dir / "lvp_icd.json").write_text(
                json.dumps({"ICD": {"library_path": "/usr/lib/libvulkan_lvp.so"}}), encoding="utf-8"
            )
            with (
                patch.object(hardware, "PCI_DEVICES_DIR", pci_dir),
                patch.object(hardware, "VULKAN_LOADER_CANDIDATES", (loader,)),
                patch.object(hardware, "DEFAULT_ICD_DIRS", (icd_dir,)),
                patch.dict(os.environ, {"VK_DRIVER_FILES": "", "VK_ICD_FILENAMES": "", "XDG_DATA_HOME": str(root / "nodata")}),
            ):
                gpus = hardware.detect_gpus()
                self.assertFalse(hardware.has_vulkan_gpu(gpus))
                self.assertEqual(hardware.recommend_backend(gpus)[0], "cpu")


class InstallerTests(unittest.TestCase):
    def test_granite_model_sha256_verification_and_offline_error(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            payload = b"granite-test-model-bytes"
            expected = hashlib.sha256(payload).hexdigest()
            model = root / "models" / installer.GRANITE_MODEL_NAME
            model.parent.mkdir(parents=True)
            model.write_bytes(payload)

            with (
                patch.object(installer, "DATA_DIR", root),
                patch.object(installer, "GRANITE_MODEL_SHA256", expected),
                patch.object(installer, "OFFLINE", True),
            ):
                self.assertEqual(installer.prepare_granite_model(None, {}), model.resolve())
                self.assertEqual(installer.prepare_granite_model(str(model), {}), model.resolve())

            with (
                patch.object(installer, "DATA_DIR", root),
                patch.object(installer, "GRANITE_MODEL_SHA256", "0" * 64),
                patch.object(installer, "OFFLINE", True),
            ):
                with self.assertRaisesRegex(installer.InstallError, "SHA-256 mismatch"):
                    installer.prepare_granite_model(str(model), {})
                with self.assertRaisesRegex(installer.InstallError, "not cached"):
                    installer.prepare_granite_model(None, {})

    def test_transcribe_source_offline_error_and_valid_tree(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            with patch.object(installer, "CACHE_DIR", root), patch.object(installer, "OFFLINE", True):
                with self.assertRaisesRegex(installer.InstallError, "not cached"):
                    installer.prepare_transcribe_source(None)

            tree = root / "transcribe_ok"
            (tree / "include").mkdir(parents=True)
            (tree / "include/transcribe.h").write_text(
                "#define TRANSCRIBE_VERSION_MAJOR 0\n"
                "#define TRANSCRIBE_VERSION_MINOR 5\n"
                "#define TRANSCRIBE_VERSION_PATCH 2\n",
                encoding="utf-8",
            )
            self.assertEqual(installer.prepare_transcribe_source(str(tree)), tree.resolve())

    def test_backend_choices_respect_explicit_and_unattended_preferences(self):
        args = installer.parse_arguments(["--yes"])
        self.assertEqual(installer.choose_backend(args, {}, []), "auto")
        self.assertEqual(installer.choose_backend(args, {"backend": "cpu"}, []), "cpu")
        args = installer.parse_arguments(["--backend", "gpu"])
        self.assertEqual(installer.choose_backend(args, {"backend": "cpu"}, []), "gpu")

    def test_selftest_requires_real_success_and_matching_backend(self):
        bad_outputs = ("", "invalid", "[]", '{"ok":false}', '{"ok":true,"backend":"cpu"}')
        for data in bad_outputs:
            with self.subTest(data=data), patch.object(
                installer, "run", return_value=SimpleNamespace(stdout=data)
            ):
                with self.assertRaises(installer.InstallError):
                    installer.verify_worker(Path("/stage"), Path("/stage/config.json"), "gpu")

        for good in ('{"ok":true,"backend":"vulkan"}', '{"ok":true,"backend":"Vulkan1"}'):
            with self.subTest(good=good), patch.object(
                installer, "run", return_value=SimpleNamespace(stdout=good)
            ):
                rep = installer.verify_worker(Path("/stage"), Path("/stage/config.json"), "gpu")
                self.assertTrue(rep["ok"])

    def test_rollback_restores_application_and_launchers(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            app = root / "app"
            old = root / "backup"
            app.mkdir()
            old.mkdir()
            (app / "version").write_text("new", encoding="utf-8")
            (old / "version").write_text("old", encoding="utf-8")
            entry = root / "dusky_trigger"
            entry.write_text("new", encoding="utf-8")
            with patch.object(installer, "APP_DIR", app):
                installer.rollback(old, {entry: (b"old trigger", 0o755)})
            self.assertEqual((app / "version").read_text(encoding="utf-8"), "old")
            self.assertEqual(entry.read_text(encoding="utf-8"), "old trigger")

    def test_custom_paths_with_spaces_are_quoted(self):
        with tempfile.TemporaryDirectory(prefix="app space ") as td:
            root = Path(td)
            app = root / "dusky_stt"
            app.mkdir()
            with (
                patch.object(installer, "APP_DIR", app),
                patch.object(installer, "BIN_DIR", root / "bin"),
            ):
                installer.install_entrypoints()
            text = (root / "bin/dusky_trigger").read_text(encoding="utf-8")
            self.assertIn("export DUSKY_APP_DIR=", text)
            self.assertIn("'"+str(app)+"'", text)
            self.assertIn("-B -s -S -X utf8", text)


class RecordingTests(unittest.TestCase):
    def session(self, root: str, **cfg):
        daemon = SimpleNamespace(
            config={"state_dir": str(root), "notifications": False, **cfg},
            worker=SimpleNamespace(
                actual_backend="cpu",
                submit_fd=Mock(return_value="job"),
                wait_result=Mock(return_value={"ok": True, "text": "Test words."}),
            ),
            _lock=threading.RLock(),
            state="recording",
        )
        return main.RecordingSession(daemon)

    def capture_fixture(self, sess, spool, read):
        read_fd, write_fd = os.pipe()
        os.write(write_fd, b"x")
        output = os.fdopen(read_fd, "rb")
        proc = Mock(stdout=output)
        proc.poll.return_value = 0
        proc.wait.return_value = 0
        try:
            with (
                patch.object(main.subprocess, "Popen", return_value=proc) as launch,
                patch.object(main.os, "read", side_effect=read),
            ):
                sess._capture_loop(spool)
            self.assertEqual(launch.call_args.args[0][0], "pw-record")
            proc.terminate.assert_called_once()
        finally:
            os.close(write_fd)
            if not output.closed:
                output.close()

    def test_stdlib_pcm_rms_level(self):
        self.assertEqual(main.pcm_rms_level(b""), 0.0)
        self.assertEqual(main.pcm_rms_level(bytes(640)), 0.0)
        mid = struct.pack("<320h", *([3000] * 320))
        self.assertAlmostEqual(main.pcm_rms_level(mid), 0.5, places=4)
        loud = struct.pack("<320h", *([32000] * 320))
        self.assertEqual(main.pcm_rms_level(loud), 1.0)

    def test_capture_is_lossless_and_does_not_recognize(self):
        with tempfile.TemporaryDirectory() as td, tempfile.TemporaryFile() as spool:
            sess = self.session(td)
            reference = b"".join(struct.pack("<1024h", *([i] * 1024)) for i in range(60))
            frames = [reference[i : i + 777] for i in range(0, len(reference), 777)]

            def read(*_):
                if frames:
                    data = frames.pop(0)
                    if not frames:
                        sess.stop_event.set()
                    return data
                return b""

            self.capture_fixture(sess, spool, read)
            spool.seek(0)
            self.assertEqual(spool.read(), reference)
            self.assertEqual(sess.samples, len(reference) // 2)
            sess.daemon.worker.submit_fd.assert_not_called()

    def test_paused_audio_is_excluded_and_stream_keeps_draining(self):
        with tempfile.TemporaryDirectory() as td, tempfile.TemporaryFile() as spool:
            sess = self.session(td)
            calls = 0

            def read(*_):
                nonlocal calls
                calls += 1
                if calls == 2:
                    sess.paused.set()
                if calls == 3:
                    sess.paused.clear()
                    sess.stop_event.set()
                return bytes([calls, 0]) * 1024 if calls <= 3 else b""

            self.capture_fixture(sess, spool, read)
            spool.seek(0)
            self.assertEqual(spool.read(), bytes([1, 0]) * 1024 + bytes([3, 0]) * 1024)

    def test_pipewire_error_is_reported_and_pipe_closed(self):
        with tempfile.TemporaryDirectory() as td, tempfile.TemporaryFile() as spool:
            sess = self.session(td)
            read_fd, write_fd = os.pipe()
            os.close(write_fd)
            output = os.fdopen(read_fd, "rb")
            proc = Mock(stdout=output)
            proc.poll.return_value = 1
            proc.wait.return_value = 1
            with patch.object(main.subprocess, "Popen", return_value=proc):
                with self.assertRaisesRegex(RuntimeError, "capture ended unexpectedly"):
                    sess._capture_loop(spool)
            self.assertTrue(output.closed)
            self.assertFalse(sess.ready.is_set())

    def test_silence_preserves_clipboard_and_uses_underscore_filename(self):
        with tempfile.TemporaryDirectory() as td:
            sess = self.session(td)
            with patch.object(main.subprocess, "run") as commands:
                sess._publish("")
            commands.assert_not_called()
            self.assertTrue(Path(sess.transcript_path).name.startswith("capture_"))
            self.assertTrue(Path(sess.transcript_path).exists())

    def test_clipboard_failure_is_reported_with_saved_text(self):
        with tempfile.TemporaryDirectory() as td:
            sess = self.session(td)
            with patch.object(
                main.subprocess, "run", side_effect=subprocess.CalledProcessError(1, ["wl-copy"])
            ):
                sess._publish("Retained text.")
            self.assertTrue(sess.errors)
            self.assertEqual(Path(sess.transcript_path).read_text(encoding="utf-8"), "Retained text.\n")

    def test_ffmpeg_preserves_samples_and_reports_errors(self):
        with tempfile.TemporaryDirectory() as td:
            wav_path = Path(td) / "sine.wav"
            subprocess.run(
                [
                    "ffmpeg",
                    "-v",
                    "error",
                    "-f",
                    "lavfi",
                    "-i",
                    "sine=frequency=440:duration=2",
                    "-ar",
                    "16000",
                    str(wav_path),
                ],
                check=True,
            )
            chunks = list(main.decode_file_to_pcm(wav_path, 1.0))
            self.assertTrue(all(isinstance(c, bytes) for c in chunks))
            self.assertEqual(sum(len(c) // 2 for c in chunks), 32000)

            gen = main.decode_file_to_pcm(wav_path, 1.0)
            next(gen)
            gen.close()

            bad = Path(td) / "bad.wav"
            bad.write_text("not audio", encoding="utf-8")
            with self.assertRaisesRegex(RuntimeError, "ffmpeg failed"):
                list(main.decode_file_to_pcm(bad, 1.0))

    def test_retry_after_worker_failure_and_cancellation(self):
        with tempfile.TemporaryDirectory() as td, tempfile.TemporaryFile() as spool:
            sess = self.session(td)
            sess.samples = 16000
            spool.write(bytes(32000))
            sess.daemon.worker.wait_result.side_effect = [
                {"ok": False, "error": "worker exited"},
                {"ok": True, "text": "Recovered."},
            ]
            self.assertEqual(sess._recognize(spool, threading.Event()), "Recovered.")
            self.assertEqual(sess.daemon.worker.submit_fd.call_count, 2)

            sess.cancel_event.set()
            with self.assertRaisesRegex(RuntimeError, "cancelled"):
                sess._recognize(spool, sess.cancel_event)

    def test_disk_spool_is_removed_on_error(self):
        with tempfile.TemporaryDirectory() as td:
            sess = self.session(td)
            with (
                patch.object(sess, "_capture_loop", side_effect=RuntimeError("failed")),
                patch.object(sess, "_publish", return_value=""),
            ):
                with self.assertRaises(RuntimeError):
                    sess.run()
            self.assertEqual(list(Path(td).iterdir()), [])


class RuntimeAndGraceTests(unittest.TestCase):
    def _make_daemon(self, state_dir: str, idle_timeout: float = 30.0):
        daemon = object.__new__(main.DuskyDaemon)
        daemon.config = {
            "schema_version": 4,
            "backend": "auto",
            "state_dir": state_dir,
            "notifications": False,
            "idle_timeout_seconds": idle_timeout,
        }
        daemon.idle_timeout = idle_timeout
        daemon._lock = threading.RLock()
        daemon._stop = threading.Event()
        daemon.state = "idle"
        daemon._session = None
        daemon._session_thread = None
        daemon._start_time = time.monotonic()
        daemon._grace_deadline = None
        daemon._jobs_completed = 0
        daemon.worker = SimpleNamespace(
            pid=4242,
            backend="gpu",
            actual_backend="vulkan",
            device_info={"device": "Test GPU", "device_type": "gpu"},
            fallback_reason="",
            ready=True,
            progress=0.0,
            stop=Mock(),
            prewarm=Mock(),
            set_backend=Mock(),
            config_path=Path(state_dir) / "config.json",
        )
        return daemon

    def test_warm_grace_retains_worker_and_status_does_not_reset_deadline(self):
        with tempfile.TemporaryDirectory() as td:
            daemon = self._make_daemon(td, idle_timeout=30.0)
            sess = SimpleNamespace(
                ready=threading.Event(),
                session_id="warmjob1",
                transcript_path="/tmp/t.txt",
                _indicator=None,
                stop_event=threading.Event(),
                cancel_event=threading.Event(),
                run_file=Mock(),
            )
            daemon._session = sess
            with patch.object(main, "gpu_runtime_status", return_value={"0000:01:00.0": "active"}):
                daemon._run_session(sess, True, Path("/audio.wav"))
                daemon.worker.stop.assert_not_called()
                self.assertFalse(daemon._stop.is_set())
                self.assertEqual(daemon.state, "idle")
                self.assertIsNotNone(daemon._grace_deadline)
                first_deadline = daemon._grace_deadline

                st = daemon.status()
                self.assertEqual(st["worker_pid"], 4242)
                self.assertGreater(st["grace_remaining_seconds"], 25.0)
                self.assertEqual(daemon._grace_deadline, first_deadline)

    def test_warm_grace_expiry_stops_daemon_and_zero_timeout_evicts_immediately(self):
        with tempfile.TemporaryDirectory() as td:
            daemon = self._make_daemon(td, idle_timeout=30.0)
            daemon._jobs_completed = 1
            daemon._grace_deadline = time.monotonic() - 0.5
            daemon._check_idle_expiry()
            self.assertEqual(daemon.state, "stopping")
            self.assertTrue(daemon._stop.is_set())

            daemon_zero = self._make_daemon(td, idle_timeout=0.0)
            sess = SimpleNamespace(
                ready=threading.Event(),
                session_id="evict0",
                transcript_path="/tmp/t.txt",
                _indicator=None,
                stop_event=threading.Event(),
                cancel_event=threading.Event(),
                run_file=Mock(),
            )
            daemon_zero._session = sess
            daemon_zero._run_session(sess, True, Path("/audio.wav"))
            daemon_zero.worker.stop.assert_called_once()
            self.assertTrue(daemon_zero._stop.is_set())

    def test_new_session_clears_grace_deadline_and_unload_evicts_immediately(self):
        with tempfile.TemporaryDirectory() as td:
            daemon = self._make_daemon(td, idle_timeout=30.0)
            daemon._grace_deadline = time.monotonic() + 25.0

            conn = Mock()
            conn.__enter__ = Mock(return_value=conn)
            conn.__exit__ = Mock(return_value=False)
            conn.recvmsg.return_value = (b'{"command":"unload"}', [], 0, None)
            daemon._handle_conn(conn)
            daemon.worker.stop.assert_called_once()
            self.assertIsNone(daemon._grace_deadline)
            self.assertTrue(daemon._stop.is_set())
            reply = json.loads(conn.sendmsg.call_args.args[0][0])
            self.assertTrue(reply["ok"])
            self.assertEqual(reply["event"], "unloaded")

    def test_prewarm_reuses_live_worker_without_respawn(self):
        with patch.object(main, "has_vulkan_gpu", return_value=False):
            manager = main.WorkerManager({"backend": "cpu"})
        proc = Mock()
        proc.pid = 777
        proc.poll.return_value = None
        sock = Mock()
        manager._proc = proc
        manager._sock = sock
        manager.ready = True
        with patch.object(main.subprocess, "Popen") as popen:
            manager.prewarm()
        popen.assert_not_called()
        self.assertEqual(manager.pid, 777)

    def test_ndjson_stream_handles_progress_and_large_transcript_without_memfd(self):
        with patch.object(main, "has_vulkan_gpu", return_value=False):
            manager = main.WorkerManager({"backend": "cpu"})
        manager._gen = 1
        manager._inflight["req1"] = 1
        proc = Mock()
        sock = Mock()
        manager._proc = proc
        manager._sock = sock

        huge_text = "Granite sentence. " * 6000  # >100 KiB inline over NDJSON stream
        wire = (
            json.dumps({"event": "ready", "ok": True, "backend": "cpu", "device": "CPU"}) + "\n"
            + json.dumps({"event": "progress", "request_id": "req1", "fraction": 0.55}) + "\n"
            + json.dumps({"ok": True, "request_id": "req1", "text": huge_text, "latency_ms": 12.3}) + "\n"
        ).encode("utf-8")
        # Split across arbitrary chunk boundaries to exercise stream reassembly.
        chunks = [wire[i : i + 97] for i in range(0, len(wire), 97)] + [b""]
        sock.recv.side_effect = chunks
        manager._reader_loop(1, proc, sock, "cpu")
        self.assertAlmostEqual(manager.progress, 0.55)
        self.assertEqual(manager._results["req1"]["text"], huge_text)

    def _run_gpu_reader(self, lines: list[dict], *, expected_exit: bool = False):
        with patch.object(main, "has_vulkan_gpu", return_value=True):
            manager = main.WorkerManager({"backend": "auto"})
        manager._gen = 1
        manager.backend = "gpu"
        manager._inflight["pending"] = 1
        if expected_exit:
            manager._discarded.add("pending")
            manager._intentional_exits.add(1)
        proc = Mock()
        sock = Mock()
        manager._proc = proc
        manager._sock = sock
        payload = "".join(json.dumps(item) + "\n" for item in lines).encode("utf-8")
        sock.recv.side_effect = [payload, b""] if payload else [b""]
        manager._reader_loop(1, proc, sock, "gpu")
        self.assertNotIn("pending", manager._inflight)
        return manager

    def test_gpu_failures_fall_back_to_cpu_while_cancellation_preserves_gpu(self):
        m_startup = self._run_gpu_reader([{"event": "ready", "ok": False, "error": "Vulkan init error"}])
        self.assertEqual(m_startup.backend, "cpu")
        self.assertIn("Vulkan init error", m_startup.fallback_reason)
        self.assertFalse(m_startup._results["pending"]["ok"])

        m_infer = self._run_gpu_reader(
            [
                {"event": "ready", "ok": True, "backend": "vulkan"},
                {"ok": False, "request_id": "pending", "error": "Vulkan OOM", "backend_error": True},
            ]
        )
        self.assertEqual(m_infer.backend, "cpu")
        self.assertFalse(m_infer._results["pending"]["ok"])

        m_crash = self._run_gpu_reader([{"event": "ready", "ok": True, "backend": "vulkan"}])
        self.assertEqual(m_crash.backend, "cpu")
        self.assertFalse(m_crash._results["pending"]["ok"])

        m_cancel = self._run_gpu_reader(
            [{"event": "ready", "ok": True, "backend": "Vulkan1"}], expected_exit=True
        )
        self.assertEqual(m_cancel.backend, "gpu")
        self.assertEqual(m_cancel.actual_backend, "vulkan")
        self.assertNotIn("pending", m_cancel._results)

    def test_gpu_timeout_and_launch_failure_fall_back_to_cpu(self):
        with patch.object(main, "has_vulkan_gpu", return_value=True):
            manager = main.WorkerManager({"backend": "auto"})
        manager.backend = "gpu"
        manager._proc = Mock()
        manager._proc.poll.return_value = None
        manager._inflight["pending"] = 1
        self.assertIsNone(manager.wait_result("pending", 0.0))
        self.assertEqual(manager.backend, "cpu")
        manager._proc.kill.assert_called_once()

        with patch.object(main, "has_vulkan_gpu", return_value=True):
            m2 = main.WorkerManager({"backend": "auto"})
        pair = socket.socketpair(socket.AF_UNIX, socket.SOCK_STREAM)
        with (
            patch.object(main.socket, "socketpair", return_value=pair),
            patch.object(main.subprocess, "Popen", side_effect=FileNotFoundError("missing worker")),
        ):
            with self.assertRaises(FileNotFoundError):
                m2.prewarm()
        self.assertEqual(m2.backend, "cpu")
        self.assertTrue(all(s.fileno() == -1 for s in pair))

    def test_second_recorder_cannot_replace_live_socket(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            config = root / "config.json"
            config.write_text(json.dumps({"schema_version": 4, "backend": "cpu"}), encoding="utf-8")
            with patch.dict(os.environ, {"XDG_RUNTIME_DIR": td}):
                daemon = main.DuskyDaemon(config)
                self.assertEqual(daemon.control_path, root / "dusky_stt/control.sock")
                inode = daemon.control_path.stat().st_ino
                try:
                    with self.assertRaisesRegex(RuntimeError, "already running"):
                        main.DuskyDaemon(config)
                    self.assertEqual(daemon.control_path.stat().st_ino, inode)
                finally:
                    daemon._listener.close()
                    daemon._instance_lock.close()


class TriggerTests(unittest.TestCase):
    def test_passive_status_never_starts_daemon(self):
        with (
            patch.object(trigger, "send_command", side_effect=FileNotFoundError),
            patch.object(trigger, "active_daemon_pid", return_value=None),
            patch.object(trigger, "ensure_running") as start,
            patch.object(trigger, "gpu_runtime_status", return_value={"0000:01:00.0": "suspended"}),
            patch.object(trigger, "read_config", return_value={"backend": "auto", "idle_timeout_seconds": 30}),
            patch.object(sys, "argv", ["dusky_trigger", "--status", "--json"]),
            contextlib.redirect_stdout(io.StringIO()) as out,
        ):
            self.assertEqual(trigger.main(), 0)
        start.assert_not_called()
        payload = json.loads(out.getvalue())
        self.assertEqual(payload["state"], "idle")
        self.assertFalse(payload["running"])
        self.assertEqual(payload["gpu_runtime_status"], {"0000:01:00.0": "suspended"})

        with (
            patch.object(trigger, "send_command", side_effect=ConnectionRefusedError),
            patch.object(trigger, "active_daemon_pid", return_value=45735),
            patch.object(trigger, "ensure_running") as start2,
            patch.object(trigger, "gpu_runtime_status", return_value={}),
            patch.object(trigger, "read_config", return_value={"backend": "auto", "idle_timeout_seconds": 30}),
            patch.object(sys, "argv", ["dusky_trigger", "--status", "--json"]),
            contextlib.redirect_stdout(io.StringIO()) as out2,
        ):
            self.assertEqual(trigger.main(), 0)
        start2.assert_not_called()
        stopping = json.loads(out2.getvalue())
        self.assertEqual(stopping["state"], "stopping")
        self.assertTrue(stopping["running"])
        self.assertEqual(stopping["pid"], 45735)

    def test_idle_backend_switch_edits_config_without_spawning_daemon(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            cfg = root / "config.json"
            cfg.write_text(json.dumps({"schema_version": 4, "backend": "auto"}), encoding="utf-8")
            with (
                patch.dict(os.environ, {"XDG_RUNTIME_DIR": str(root / "rt"), "DUSKY_CONFIG": str(cfg)}),
                patch.object(trigger, "ensure_running") as start,
                patch.object(trigger, "gpu_runtime_status", return_value={}),
            ):
                resp = trigger.set_backend_offline_or_live("cpu", 5.0)
            start.assert_not_called()
            self.assertTrue(resp["ok"])
            self.assertFalse(resp["running"])
            self.assertEqual(json.loads(cfg.read_text(encoding="utf-8"))["backend"], "cpu")

    def test_wait_tracks_exact_job_without_restarting_daemon(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / "transcripts").mkdir()
            (root / "jobs").mkdir()
            text = root / "transcripts/capture_20261201_120000_exact.txt"
            text.write_text("Hello, world.\n", encoding="utf-8")
            (root / "jobs/exact.json").write_text(
                json.dumps({"ok": True, "path": str(text), "job": "exact"}), encoding="utf-8"
            )
            with (
                patch.object(trigger, "transcripts_dir", return_value=root / "transcripts"),
                patch.object(trigger, "send_command", side_effect=AssertionError("must not query")),
                contextlib.redirect_stdout(io.StringIO()) as out,
            ):
                res = trigger.wait_for_transcript(0.0, "exact")
            self.assertTrue(res["ok"])
            self.assertEqual(out.getvalue(), "Hello, world.\n")

            (root / "jobs/fail.json").write_text('{"ok":false,"error":"failure"}', encoding="utf-8")
            with patch.object(trigger, "transcripts_dir", return_value=root / "transcripts"):
                self.assertFalse(trigger.wait_for_transcript(0.0, "fail")["ok"])

    def test_endpoint_disappearing_retries_before_delivery(self):
        send = trigger.send_command
        with tempfile.TemporaryDirectory() as td:
            with (
                patch.object(trigger, "ensure_running"),
                patch.object(trigger, "control_path", return_value=Path(td) / "missing.sock"),
                patch.object(trigger, "send_command", return_value={"ok": True}) as retry,
                patch.object(trigger.socket, "socket") as connect,
            ):
                self.assertTrue(send({"command": "toggle"})["ok"])
            retry.assert_called_once_with(
                {"command": "toggle"}, timeout=trigger.DEFAULT_TIMEOUT, start_process=True, _retries=1
            )
            connect.assert_not_called()

    def test_unload_and_backend_handle_stopping_daemon_idempotently(self):
        with (
            patch.object(trigger, "active_daemon_pid", return_value=45735),
            patch.object(
                trigger,
                "send_command",
                return_value={"ok": False, "error": "recording process stopping", "retry": True},
            ),
            patch.object(trigger, "wait_for_exit") as wait_exit,
        ):
            res = trigger.unload_running(5.0)
        self.assertTrue(res["ok"])
        self.assertEqual(res["event"], "already_unloaded")
        wait_exit.assert_called_once_with(20.0, pid=45735)

        with (
            patch.object(trigger, "active_daemon_pid", return_value=45735),
            patch.object(
                trigger,
                "send_command",
                return_value={"ok": False, "error": "busy", "state": "recording"},
            ),
            patch.object(trigger, "wait_for_exit") as wait_busy,
        ):
            busy = trigger.unload_running(5.0)
        self.assertFalse(busy["ok"])
        self.assertEqual(busy["error"], "busy")
        wait_busy.assert_not_called()

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            cfg = root / "config.json"
            cfg.write_text(json.dumps({"schema_version": 4, "backend": "auto"}), encoding="utf-8")
            with (
                patch.dict(os.environ, {"XDG_RUNTIME_DIR": str(root / "rt"), "DUSKY_CONFIG": str(cfg)}),
                patch.object(trigger, "active_daemon_pid", side_effect=[45735, None]),
                patch.object(
                    trigger,
                    "send_command",
                    return_value={"ok": False, "error": "recording process stopping", "retry": True},
                ),
                patch.object(trigger, "runtime_available", return_value=False),
                patch.object(trigger, "wait_for_exit") as wait_be,
                patch.object(trigger, "gpu_runtime_status", return_value={}),
            ):
                switched = trigger.set_backend_offline_or_live("gpu", 5.0)
            wait_be.assert_called_once_with(20.0, pid=45735)
            self.assertTrue(switched["ok"])
            self.assertEqual(json.loads(cfg.read_text(encoding="utf-8"))["backend"], "gpu")

    def test_runtime_log_rotation_and_synchronous_notification(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            log = root / "runtime.log"
            log.write_bytes(b"a" * 32)
            trigger.rotate_runtime_log(log, max_bytes=64)
            self.assertTrue(log.exists())
            self.assertFalse((root / "runtime.log.1").exists())

            log.write_bytes(b"b" * 128)
            trigger.rotate_runtime_log(log, max_bytes=64)
            self.assertFalse(log.exists())
            self.assertEqual((root / "runtime.log.1").read_bytes(), b"b" * 128)

            daemon = SimpleNamespace(
                config={"state_dir": str(root), "notifications": True},
                worker=SimpleNamespace(actual_backend="cpu"),
                _lock=threading.RLock(),
                state="idle",
            )
            sess = main.RecordingSession(daemon)
            with patch.object(main.subprocess, "run") as notify:
                sess._notify("Copied transcription", "Hello world")
            notify.assert_called_once()
            cmd = notify.call_args.args[0]
            self.assertIn("string:x-canonical-private-synchronous:dusky_stt", cmd)

    def test_worker_scopes_vk_driver_files_and_config_reload_evicts_changed_gpu(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            cfg_path = root / "config.json"
            cfg_path.write_text(
                json.dumps(
                    {
                        "schema_version": 4,
                        "backend": "auto",
                        "gpu_device": "auto",
                        "state_dir": str(root),
                        "idle_timeout_seconds": 30,
                        "finalize_timeout_seconds": 120,
                    }
                ),
                encoding="utf-8",
            )
            fake_gpu = {"pci_id": "0000:00:02.0", "device_name": "Intel Iris Xe"}
            with (
                patch.object(main, "has_vulkan_gpu", return_value=True),
                patch.object(
                    main,
                    "resolve_worker_target",
                    return_value=("gpu", fake_gpu, "/usr/share/vulkan/icd.d/intel_icd.json", "compositor"),
                ),
            ):
                manager = main.WorkerManager(json.loads(cfg_path.read_text(encoding="utf-8")), cfg_path)
            proc = Mock()
            proc.pid = 888
            proc.poll.return_value = None
            sock_mock = Mock()
            with (
                patch.object(main.subprocess, "Popen", return_value=proc) as popen,
                patch.object(main.threading, "Thread"),
                patch.dict(os.environ, {"VK_ICD_FILENAMES": "/tmp/legacy.json"}),
            ):
                with manager._selection_lock:
                    manager._spawn_locked()
            manager._proc = None
            if manager._sock:
                manager._sock.close()
                manager._sock = None
            cmd = popen.call_args.args[0]
            self.assertIn("--gpu-device", cmd)
            self.assertIn("0000:00:02.0", cmd)
            env = popen.call_args.kwargs["env"]
            self.assertEqual(env.get("VK_DRIVER_FILES"), "/usr/share/vulkan/icd.d/intel_icd.json")
            self.assertNotIn("VK_ICD_FILENAMES", env)

            daemon = object.__new__(main.DuskyDaemon)
            daemon.config_path = cfg_path
            daemon.config = json.loads(cfg_path.read_text(encoding="utf-8"))
            daemon._config_stamp = main.DuskyDaemon._read_config_stamp(cfg_path)
            daemon.idle_timeout = 30.0
            daemon._lock = threading.RLock()
            daemon._stop = threading.Event()
            daemon.state = "idle"
            daemon._session = None
            daemon._session_thread = None
            daemon._start_time = time.monotonic()
            daemon._grace_deadline = time.monotonic() + 20.0
            daemon._jobs_completed = 1
            daemon.worker = Mock(pid=888, backend="gpu", actual_backend="vulkan", device_info={}, fallback_reason="", ready=True, progress=0.0, target_gpu=fake_gpu, config_path=cfg_path)

            cfg_updated = json.loads(cfg_path.read_text(encoding="utf-8"))
            cfg_updated["backend"] = "cpu"
            cfg_path.write_text(json.dumps(cfg_updated), encoding="utf-8")
            changed, evicted = daemon.refresh_config_if_stale()
            self.assertTrue(changed)
            self.assertTrue(evicted)
            daemon.worker.set_backend.assert_called_once_with("cpu", "auto", update_gpu_device=True)

    def test_device_switcher_and_tui_schema_preserves_detached_gpu(self):
        fake_gpus = [
            {
                "pci_id": "0000:00:02.0",
                "vendor_id": "0x8086",
                "device_id": "0x46a6",
                "vendor": "intel",
                "device_name": "Intel Iris Xe Graphics",
                "driver": "i915",
                "boot_vga": True,
                "device_type": "igpu",
                "runtime_status": "active",
                "awake": True,
                "drm_card": "card0",
                "connected_outputs": 1,
                "connected_connectors": ["card0-eDP-1"],
                "has_internal_panel": True,
                "compositor_primary": True,
                "vulkan_capable": True,
                "icd_paths": ["/usr/share/vulkan/icd.d/intel_icd.json"],
            },
            {
                "pci_id": "0000:01:00.0",
                "vendor_id": "0x10de",
                "device_id": "0x25a0",
                "vendor": "nvidia",
                "device_name": "NVIDIA GeForce RTX 3050 Ti Mobile",
                "driver": "nvidia",
                "boot_vga": False,
                "device_type": "gpu",
                "runtime_status": "suspended",
                "awake": False,
                "drm_card": "card1",
                "connected_outputs": 0,
                "connected_connectors": [],
                "has_internal_panel": False,
                "compositor_primary": False,
                "vulkan_capable": True,
                "icd_paths": ["/usr/share/vulkan/icd.d/nvidia_icd.json"],
            },
        ]
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            cfg = root / "config.json"
            cfg.write_text(json.dumps({"schema_version": 4, "backend": "auto", "gpu_device": "auto"}), encoding="utf-8")
            with (
                patch.dict(os.environ, {"XDG_RUNTIME_DIR": str(root / "rt"), "DUSKY_CONFIG": str(cfg)}),
                patch.object(trigger, "detect_gpus", return_value=fake_gpus),
                patch.object(trigger, "gpu_runtime_status", return_value={"0000:01:00.0": "suspended"}),
            ):
                sw = trigger.set_device_target("nvidia", 5.0)
                self.assertTrue(sw["ok"])
                saved = json.loads(cfg.read_text(encoding="utf-8"))
                self.assertEqual(saved["backend"], "gpu")
                self.assertEqual(saved["gpu_device"], "0000:01:00.0")

                bad = trigger.set_device_target("99:99.0", 5.0)
                self.assertFalse(bad["ok"])

                auto_sw = trigger.set_backend_offline_or_live("auto", 5.0)
                self.assertTrue(auto_sw["ok"])
                self.assertEqual(json.loads(cfg.read_text(encoding="utf-8"))["gpu_device"], "auto")

                cfg.write_text(json.dumps({"schema_version": 4, "backend": "gpu", "gpu_device": "0000:09:00.0"}), encoding="utf-8")
                tui_py = __import__("shutil").which("python3") or sys.executable
                res = subprocess.run(
                    [
                        tui_py,
                        "-c",
                        "import importlib.util, sys; spec = importlib.util.spec_from_file_location('tg', sys.argv[1]); mod = importlib.util.module_from_spec(spec); spec.loader.exec_module(mod); dev = [x for x in mod.SCHEMA[0] if x.key == 'gpu_device'][0]; assert mod.ENGINE_TYPE == 'json' and '0000:09:00.0' in dev.options and 'auto' in dev.options",
                        str(ROOT / "tui_granite.py"),
                    ],
                    env={**os.environ, "DUSKY_CONFIG": str(cfg), "DUSKY_APP_DIR": str(root)},
                    capture_output=True,
                    text=True,
                )
                self.assertEqual(res.returncode, 0, res.stderr)


if __name__ == "__main__":
    unittest.main()
