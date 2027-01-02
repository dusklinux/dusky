"""Unit tests for ffmpeg/ffprobe media pipeline, multi-channel handling, and batch planning."""

import math
import shutil
import struct
import subprocess
import tempfile
import unittest
import wave
from pathlib import Path
from typing import Any

import dusky_media as dm


class _StubWorker:
    def __init__(self, *, fail: bool = False) -> None:
        self.fail = fail
        self.calls: list[dict[str, Any]] = []

    def enhance_pcm_file(
        self,
        in_path: Path,
        out_path: Path,
        options: dict[str, Any],
        *,
        model_variant: str | None = None,
        cancel_event: Any = None,
        progress_cb: Any = None,
    ) -> dict[str, Any]:
        if self.fail:
            raise RuntimeError("injected worker failure")
        raw = in_path.read_bytes()
        in_samples = len(raw) // 2
        in_sr = int(options["sample_rate"])
        bwe = options["bwe"]
        out_sr = int(bwe) if bwe is not None else in_sr
        if out_sr == in_sr:
            out_bytes = raw
            out_samples = in_samples
        else:
            out_samples = max(1, round(in_samples * out_sr / in_sr))
            out_bytes = b"\x10\x00" * out_samples
        out_path.write_bytes(out_bytes)
        self.calls.append({"in_samples": in_samples, "out_samples": out_samples, "options": dict(options)})
        if progress_cb is not None:
            progress_cb(1.0)
        return {
            "input_samples": in_samples,
            "output_samples": out_samples,
            "input_sample_rate": in_sr,
            "output_sample_rate": out_sr,
            "latency_ms": 5.0,
            "backend": "cpu",
            "device": "CPU",
            "model_variant": model_variant or "re-use",
        }


def _write_wav(path: Path, sr: int, channels: int, duration_s: float) -> None:
    n = max(1, int(round(sr * duration_s)))
    buf = bytearray(n * channels * 2)
    for i in range(n):
        t = i / sr
        for c in range(channels):
            freq = 220.0 + c * 110.0
            val = int(round(0.25 * 32767.0 * math.sin(2.0 * math.pi * freq * t)))
            struct.pack_into("<h", buf, (i * channels + c) * 2, val)
    with wave.open(str(path), "wb") as wf:
        wf.setnchannels(channels)
        wf.setsampwidth(2)
        wf.setframerate(sr)
        wf.writeframes(buf.take_bytes())


@unittest.skipUnless(shutil.which("ffmpeg") and shutil.which("ffprobe"), "ffmpeg/ffprobe required")
class MediaPipelineTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="test_media_")
        self.root = Path(self._tmp.name)
        self.state_dir = self.root / "state"
        self.state_dir.mkdir()
        self.cfg = {
            "model_variant": "re-use",
            "chunk_size_in_seconds": 5.0,
            "hop_length_portion": 0.5,
            "bwe_hz": 0,
            "channel_mode": "preserve",
            "output_format": "flac",
            "output_suffix": "_enhanced",
            "overwrite": False,
            "state_dir": str(self.state_dir),
        }

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_stereo_preserve_and_mono_downmix(self) -> None:
        src = self.root / "stereo_44k.wav"
        _write_wav(src, 44100, 2, 0.4)

        out_preserve = self.root / "out_stereo.flac"
        w1 = _StubWorker()
        item1 = dm.plan_batch([src], out_preserve, self.cfg)[0]
        res1 = dm.enhance_media_item(item1, w1, self.cfg)  # type: ignore[arg-type]
        self.assertTrue(res1["ok"])
        self.assertEqual(len(w1.calls), 2)
        self.assertEqual(dm.probe_media(out_preserve)["channels"], 2)

        out_mono = self.root / "out_mono.flac"
        w2 = _StubWorker()
        item2 = dm.plan_batch([src], out_mono, self.cfg)[0]
        res2 = dm.enhance_media_item(item2, w2, self.cfg, {"channel_mode": "mono"})  # type: ignore[arg-type]
        self.assertTrue(res2["ok"])
        self.assertEqual(len(w2.calls), 1)
        self.assertEqual(dm.probe_media(out_mono)["channels"], 1)

    def test_96khz_clamping_bwe_and_ultrashort_pad_trim(self) -> None:
        src_96 = self.root / "hi96.wav"
        _write_wav(src_96, 96000, 1, 0.2)
        out_96 = self.root / "hi96_out.wav"
        w_clamp = _StubWorker()
        item = dm.plan_batch([src_96], out_96, self.cfg)[0]
        res = dm.enhance_media_item(item, w_clamp, self.cfg)  # type: ignore[arg-type]
        self.assertEqual(res["sample_rate_out"], 48000)
        self.assertEqual(w_clamp.calls[0]["options"]["sample_rate"], 48000)
        self.assertIsNone(w_clamp.calls[0]["options"]["bwe"])

        src_16 = self.root / "nar16.wav"
        _write_wav(src_16, 16000, 1, 0.25)
        out_bwe = self.root / "wide48.flac"
        w_bwe = _StubWorker()
        item_bwe = dm.plan_batch([src_16], out_bwe, self.cfg)[0]
        res_bwe = dm.enhance_media_item(item_bwe, w_bwe, self.cfg, {"bwe_hz": 48000})  # type: ignore[arg-type]
        self.assertEqual(res_bwe["sample_rate_out"], 48000)
        self.assertEqual(w_bwe.calls[0]["options"]["bwe"], 48000)
        self.assertEqual(dm.probe_media(out_bwe)["sample_rate"], 48000)

        src_short = self.root / "short_20ms.wav"
        _write_wav(src_short, 16000, 1, 0.02)  # 320 samples (< min_padded_samples(16000)=640)
        out_short = self.root / "short_out.wav"
        w_short = _StubWorker()
        item_short = dm.plan_batch([src_short], out_short, self.cfg)[0]
        dm.enhance_media_item(item_short, w_short, self.cfg)  # type: ignore[arg-type]
        self.assertGreaterEqual(w_short.calls[0]["in_samples"], dm.min_padded_samples(16000))
        with wave.open(str(out_short), "rb") as wf:
            self.assertEqual(wf.getnframes(), 320)

    def test_mp3_attached_pic_not_misclassified_as_video(self) -> None:
        wav_src = self.root / "voice.wav"
        cover = self.root / "cover.jpg"
        mp3_src = self.root / "tagged.mp3"
        _write_wav(wav_src, 16000, 1, 0.3)
        subprocess.run(
            ["ffmpeg", "-hide_banner", "-loglevel", "error", "-y", "-f", "lavfi", "-i", "color=c=blue:s=16x16:d=0.1", "-frames:v", "1", str(cover)],
            check=True,
        )
        subprocess.run(
            [
                "ffmpeg", "-hide_banner", "-loglevel", "error", "-y",
                "-i", str(wav_src), "-i", str(cover),
                "-map", "0:a:0", "-map", "1:v:0",
                "-c:a", "libmp3lame", "-c:v", "copy", "-disposition:v:0", "attached_pic",
                str(mp3_src),
            ],
            check=True,
        )
        info = dm.probe_media(mp3_src)
        self.assertFalse(info["has_video"])
        self.assertTrue(info["has_attached_pic"])

        # Encoding to WAV must strip attached_pic cleanly without ffmpeg error.
        out_wav = self.root / "tagged_out.wav"
        item = dm.plan_batch([mp3_src], out_wav, self.cfg)[0]
        res = dm.enhance_media_item(item, _StubWorker(), self.cfg)  # type: ignore[arg-type]
        self.assertTrue(res["ok"])
        self.assertFalse(res["is_video"])

    def test_mp4_video_stream_copy_and_audio_offset(self) -> None:
        wav_src = self.root / "vid_audio.wav"
        mp4_in = self.root / "clip.mp4"
        mp4_out = self.root / "clip_clean.mp4"
        _write_wav(wav_src, 16000, 1, 0.8)
        subprocess.run(
            [
                "ffmpeg", "-hide_banner", "-loglevel", "error", "-y",
                "-f", "lavfi", "-i", "testsrc2=size=128x96:rate=10:duration=0.8",
                "-itsoffset", "0.08", "-i", str(wav_src),
                "-map", "0:v:0", "-map", "1:a:0",
                "-c:v", "libx264", "-pix_fmt", "yuv420p", "-preset", "ultrafast",
                "-c:a", "aac", "-b:a", "96k",
                str(mp4_in),
            ],
            check=True,
        )
        info = dm.probe_media(mp4_in)
        self.assertTrue(info["has_video"])
        item = dm.plan_batch([mp4_in], mp4_out, self.cfg)[0]
        res = dm.enhance_media_item(item, _StubWorker(), self.cfg)  # type: ignore[arg-type]
        self.assertTrue(res["ok"])
        self.assertTrue(res["is_video"])

        def _vmd5(p: Path) -> str:
            return subprocess.check_output(
                ["ffmpeg", "-hide_banner", "-loglevel", "error", "-i", str(p), "-map", "0:v:0", "-c", "copy", "-f", "md5", "-"],
                text=True,
            ).strip()

        self.assertEqual(_vmd5(mp4_in), _vmd5(mp4_out))

    def test_batch_collision_skip_loop_overwrite_refusal_and_temp_cleanup(self) -> None:
        batch_dir = self.root / "batch"
        batch_dir.mkdir()
        _write_wav(batch_dir / "clip.wav", 16000, 1, 0.1)
        subprocess.run(
            ["ffmpeg", "-hide_banner", "-loglevel", "error", "-y", "-i", str(batch_dir / "clip.wav"), str(batch_dir / "clip.mp3")],
            check=True,
        )
        _write_wav(batch_dir / "already_enhanced.wav", 16000, 1, 0.1)

        plan = dm.plan_batch([batch_dir], None, self.cfg)
        self.assertEqual(len(plan), 2)
        names = sorted(Path(p["output_path"]).name for p in plan)
        self.assertEqual(names, ["clip_mp3_enhanced.flac", "clip_wav_enhanced.flac"])

        # Refuse in-place overwrite
        with self.assertRaises(dm.MediaError):
            dm.plan_batch([batch_dir / "clip.wav"], batch_dir / "clip.wav", self.cfg)

        # Atomic temp cleanup on worker failure
        bad_out = self.root / "fail_out.flac"
        item = dm.plan_batch([batch_dir / "clip.wav"], bad_out, self.cfg)[0]
        with self.assertRaises(RuntimeError):
            dm.enhance_media_item(item, _StubWorker(fail=True), self.cfg)  # type: ignore[arg-type]
        self.assertFalse(bad_out.exists())
        self.assertEqual(list(self.root.glob(".*.tmp.*")), [])


if __name__ == "__main__":
    unittest.main()
