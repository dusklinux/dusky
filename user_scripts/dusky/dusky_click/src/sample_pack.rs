use std::collections::HashMap;
use std::fs::{self, File};
use std::io;
use std::os::unix::fs::MetadataExt;
use std::path::{Component, Path, PathBuf};

use serde::Deserialize;
use symphonia::core::audio::SampleBuffer;
use symphonia::core::codecs::{CODEC_TYPE_NULL, DecoderOptions};
use symphonia::core::errors::Error as SymphoniaError;
use symphonia::core::formats::FormatOptions;
use symphonia::core::io::MediaSourceStream;
use symphonia::core::meta::MetadataOptions;
use symphonia::core::probe::Hint;

/// Covers full Linux evdev keycode space (0..=KEY_MAX = 0x2ff = 767).
pub const EVDEV_TABLE_LEN: usize = 768;
pub const UNMAPPED_CLIP: u16 = u16::MAX;

const MAX_UNIQUE_CLIPS: usize = (u16::MAX as usize) - 1;
const MIN_CLIP_SAMPLE_RATE: u32 = 8_000;
const MAX_CLIP_SAMPLE_RATE: u32 = 192_000;
const MAX_CLIP_SECONDS: usize = 10;

/// Decoded, deduplicated audio clip stored in native mono (1ch) or interleaved stereo (2ch) f32.
/// Invariants guaranteed at load time:
/// - `channels` is strictly `1` or `2`
/// - `frame_count >= 1`
/// - `samples.len() == frame_count * channels as usize`
/// - every sample is finite
#[derive(Debug, Clone)]
pub struct DecodedClip {
    pub samples: Box<[f32]>,
    pub sample_rate: u32,
    pub channels: u8,
    pub frame_count: usize,
}

impl DecodedClip {
    #[inline]
    pub fn frame_count(&self) -> usize {
        self.frame_count
    }

    #[inline]
    pub fn is_stereo(&self) -> bool {
        self.channels == 2
    }

    #[inline]
    pub fn sample_mono(&self, frame: usize) -> f32 {
        self.samples[frame]
    }

    #[inline]
    pub fn sample_stereo(&self, frame: usize) -> (f32, f32) {
        let base = frame * 2;
        (self.samples[base], self.samples[base + 1])
    }
}

/// Immutable, RT-thread-owned soundpack bank with inline O(1) evdev keycode lookup.
#[derive(Debug)]
pub struct SampleBank {
    pub pack_name: Box<str>,
    pub clips: Box<[DecodedClip]>,
    pub mappings: [u16; EVDEV_TABLE_LEN],
    pub defaults: Box<[u16]>,
}

const _: () = assert!(std::mem::align_of::<SampleBank>() >= 2);

impl SampleBank {
    #[inline]
    pub fn clip_index_for_keycode(&self, code: u16) -> Option<u16> {
        let idx = *self.mappings.get(code as usize)?;
        if idx == UNMAPPED_CLIP || (idx as usize) >= self.clips.len() {
            None
        } else {
            Some(idx)
        }
    }

    #[inline]
    pub fn default_clip_index(&self, rng_val: u64) -> Option<u16> {
        if self.defaults.is_empty() {
            return None;
        }
        let slot = (rng_val as usize) % self.defaults.len();
        let idx = self.defaults[slot];
        if (idx as usize) < self.clips.len() {
            Some(idx)
        } else {
            None
        }
    }

    #[cfg(test)]
    fn clip_for_keycode(&self, code: u16) -> Option<&DecodedClip> {
        let idx = self.clip_index_for_keycode(code)?;
        self.clips.get(idx as usize)
    }

    pub fn unique_clip_count(&self) -> usize {
        self.clips.len()
    }

    pub fn mapped_key_count(&self) -> usize {
        self.mappings
            .iter()
            .filter(|&&idx| idx != UNMAPPED_CLIP)
            .count()
    }

    pub fn approx_ram_bytes(&self) -> usize {
        let clip_bytes: usize = self
            .clips
            .iter()
            .map(|c| c.samples.len() * std::mem::size_of::<f32>())
            .sum();
        std::mem::size_of::<Self>()
            + self.pack_name.len()
            + self.clips.len() * std::mem::size_of::<DecodedClip>()
            + self.defaults.len() * std::mem::size_of::<u16>()
            + clip_bytes
    }
}

/// Lightweight metadata fingerprint computed strictly from stat() calls (no audio reads).
/// Lets SIGHUP skip re-decoding when only DSP parameters changed while still detecting
/// edits to `config.json` or any clip file inside the active pack.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct PackSignature {
    pub hash: u64,
}

#[derive(Debug, Clone)]
pub struct PackTracker {
    pack_dir: PathBuf,
    pack_name: String,
    tracked_files: Vec<PathBuf>,
    signature: PackSignature,
}

impl PackTracker {
    pub fn is_unchanged(&self, pack_dir: &Path, pack_name: &str) -> bool {
        if self.pack_dir != pack_dir || self.pack_name != pack_name {
            return false;
        }
        let current = compute_pack_signature(&self.pack_dir, &self.tracked_files);
        current == self.signature
    }
}

pub struct LoadedPack {
    pub bank: Box<SampleBank>,
    pub tracker: PackTracker,
    pub skipped_clips: usize,
}

#[derive(Debug, Deserialize)]
struct PackConfigJson {
    #[serde(default)]
    defaults: Vec<String>,
    #[serde(default)]
    mappings: HashMap<String, String>,
}

fn fnv1a_update(hash: &mut u64, bytes: &[u8]) {
    const FNV_PRIME: u64 = 0x0000_0100_0000_01B3;
    for &b in bytes {
        *hash ^= u64::from(b);
        *hash = hash.wrapping_mul(FNV_PRIME);
    }
}

fn hash_path_metadata(hash: &mut u64, path: &Path) {
    fnv1a_update(hash, path.as_os_str().as_encoded_bytes());
    match fs::metadata(path) {
        Ok(meta) => {
            fnv1a_update(hash, &[1]);
            fnv1a_update(hash, &meta.ino().to_le_bytes());
            fnv1a_update(hash, &meta.len().to_le_bytes());
            fnv1a_update(hash, &meta.mtime().to_le_bytes());
            fnv1a_update(hash, &meta.mtime_nsec().to_le_bytes());
        }
        Err(_) => {
            fnv1a_update(hash, &[0]);
        }
    }
}

fn compute_pack_signature(pack_dir: &Path, tracked_files: &[PathBuf]) -> PackSignature {
    let mut hash: u64 = 0xCBF2_9CE4_8422_2325;
    hash_path_metadata(&mut hash, pack_dir);
    hash_path_metadata(&mut hash, &pack_dir.join("config.json"));
    for path in tracked_files {
        hash_path_metadata(&mut hash, path);
    }
    PackSignature { hash }
}

fn validate_clip_relpath(raw: &str) -> Result<PathBuf, String> {
    let trimmed = raw.trim();
    if trimmed.is_empty() || trimmed.contains('\0') {
        return Err("empty clip path".to_owned());
    }
    let path = Path::new(trimmed);
    if path.is_absolute() {
        return Err(format!("absolute clip path rejected: {trimmed}"));
    }
    let mut normalized = PathBuf::new();
    let mut has_normal = false;
    for comp in path.components() {
        match comp {
            Component::Normal(part) => {
                normalized.push(part);
                has_normal = true;
            }
            Component::CurDir => {}
            Component::ParentDir | Component::RootDir | Component::Prefix(_) => {
                return Err(format!("invalid clip path traversal rejected: {trimmed}"));
            }
        }
    }
    if !has_normal {
        return Err(format!("empty normalized clip path: {trimmed}"));
    }
    Ok(normalized)
}

#[inline]
fn sanitize_sample(s: f32) -> f32 {
    if s.is_finite() { s } else { 0.0 }
}

fn decode_audio_file(path: &Path) -> Result<DecodedClip, String> {
    let file =
        File::open(path).map_err(|err| format!("Failed to open {}: {err}", path.display()))?;
    let mss = MediaSourceStream::new(Box::new(file), Default::default());

    let mut hint = Hint::new();
    if let Some(ext) = path.extension().and_then(|e| e.to_str()) {
        hint.with_extension(&ext.to_ascii_lowercase());
    }

    let probed = symphonia::default::get_probe()
        .format(
            &hint,
            mss,
            &FormatOptions::default(),
            &MetadataOptions::default(),
        )
        .map_err(|err| format!("Failed to probe {}: {err}", path.display()))?;

    let mut format = probed.format;
    let track = format
        .tracks()
        .iter()
        .find(|t| t.codec_params.codec != CODEC_TYPE_NULL)
        .ok_or_else(|| format!("No supported audio track in {}", path.display()))?;
    let track_id = track.id;
    let codec_params = track.codec_params.clone();

    let mut decoder = symphonia::default::get_codecs()
        .make(&codec_params, &DecoderOptions::default())
        .map_err(|err| format!("Failed to initialize decoder for {}: {err}", path.display()))?;

    let mut sample_buf: Option<SampleBuffer<f32>> = None;
    let mut buf_cap: usize = 0;
    let mut buf_spec: Option<(u32, usize)> = None;

    let mut out_rate: Option<u32> = codec_params.sample_rate;
    let mut out_channels: Option<u8> = None;
    let mut samples: Vec<f32> = Vec::new();
    let mut frames_decoded: usize = 0;
    let mut max_frames: usize = MAX_CLIP_SAMPLE_RATE as usize * MAX_CLIP_SECONDS;

    loop {
        let packet = match format.next_packet() {
            Ok(pkt) => pkt,
            Err(SymphoniaError::IoError(ref err)) if err.kind() == io::ErrorKind::UnexpectedEof => {
                break;
            }
            Err(SymphoniaError::ResetRequired) => {
                decoder.reset();
                continue;
            }
            Err(err) => {
                if frames_decoded > 0 {
                    break;
                }
                return Err(format!("Failed reading packet in {}: {err}", path.display()));
            }
        };

        if packet.track_id() != track_id {
            continue;
        }

        let decoded = match decoder.decode(&packet) {
            Ok(d) => d,
            Err(SymphoniaError::DecodeError(_)) => continue,
            Err(SymphoniaError::IoError(ref err)) if err.kind() == io::ErrorKind::UnexpectedEof => {
                break;
            }
            Err(SymphoniaError::ResetRequired) => {
                decoder.reset();
                continue;
            }
            Err(err) => {
                if frames_decoded > 0 {
                    break;
                }
                return Err(format!("Failed decoding {}: {err}", path.display()));
            }
        };

        if decoded.frames() == 0 {
            continue;
        }

        let spec = *decoded.spec();
        let src_channels = spec.channels.count();
        if src_channels == 0 {
            continue;
        }

        if out_rate.is_none() || frames_decoded == 0 {
            let sr = spec.rate;
            if !(MIN_CLIP_SAMPLE_RATE..=MAX_CLIP_SAMPLE_RATE).contains(&sr) {
                return Err(format!(
                    "Unsupported sample rate {sr} Hz in {}",
                    path.display()
                ));
            }
            out_rate = Some(sr);
            max_frames = (sr as usize).saturating_mul(MAX_CLIP_SECONDS);
        }

        let target_channels = *out_channels.get_or_insert(if src_channels == 1 { 1 } else { 2 });

        // Reallocate SampleBuffer whenever Ogg Vorbis switches to a larger block size or spec changes.
        let need_new_buf = sample_buf.is_none()
            || decoded.capacity() > buf_cap
            || buf_spec != Some((spec.rate, src_channels));
        if need_new_buf {
            buf_cap = decoded.capacity();
            buf_spec = Some((spec.rate, src_channels));
            sample_buf = Some(SampleBuffer::<f32>::new(buf_cap as u64, spec));
        }

        let sbuf = sample_buf.as_mut().expect("SampleBuffer initialized");
        sbuf.copy_interleaved_ref(decoded);
        let interleaved = sbuf.samples();

        let remaining_frames = max_frames.saturating_sub(frames_decoded);
        if remaining_frames == 0 {
            break;
        }

        let packet_frames = (interleaved.len() / src_channels).min(remaining_frames);
        samples.reserve(packet_frames * target_channels as usize);

        match (src_channels, target_channels) {
            (1, 1) => {
                for &s in &interleaved[..packet_frames] {
                    samples.push(sanitize_sample(s));
                }
            }
            (2, 2) => {
                for &s in &interleaved[..packet_frames * 2] {
                    samples.push(sanitize_sample(s));
                }
            }
            (1, 2) => {
                for &s in &interleaved[..packet_frames] {
                    let v = sanitize_sample(s);
                    samples.push(v);
                    samples.push(v);
                }
            }
            (_, 1) => {
                let inv = 1.0 / src_channels as f32;
                for frame in interleaved.chunks_exact(src_channels).take(packet_frames) {
                    let mut sum = 0.0_f32;
                    for &s in frame {
                        sum += sanitize_sample(s);
                    }
                    samples.push(sum * inv);
                }
            }
            (_, 2) => {
                // Downmix >2 channels cleanly to stereo by keeping L/R and folding extra channels.
                let extra = (src_channels - 2) as f32;
                let norm = 1.0 / (1.0 + 0.5 * extra);
                for frame in interleaved.chunks_exact(src_channels).take(packet_frames) {
                    let mut l = sanitize_sample(frame[0]);
                    let mut r = sanitize_sample(frame[1]);
                    for &s in &frame[2..] {
                        let c = sanitize_sample(s) * 0.5;
                        l += c;
                        r += c;
                    }
                    samples.push(l * norm);
                    samples.push(r * norm);
                }
            }
            _ => unreachable!("target_channels is strictly 1 or 2"),
        }

        frames_decoded += packet_frames;
        if frames_decoded >= max_frames {
            break;
        }
    }

    let sample_rate = out_rate
        .filter(|&sr| (MIN_CLIP_SAMPLE_RATE..=MAX_CLIP_SAMPLE_RATE).contains(&sr))
        .ok_or_else(|| format!("Invalid or missing sample rate in {}", path.display()))?;
    let channels = out_channels.unwrap_or(1);

    if frames_decoded == 0 || samples.is_empty() {
        return Err(format!("Decoded 0 audio frames in {}", path.display()));
    }

    debug_assert_eq!(samples.len(), frames_decoded * channels as usize);

    Ok(DecodedClip {
        samples: samples.into_boxed_slice(),
        sample_rate,
        channels,
        frame_count: frames_decoded,
    })
}

/// Checks whether a pack directory contains a readable `config.json` file.
pub fn pack_has_config(pack_dir: &Path) -> bool {
    pack_dir.join("config.json").is_file()
}

/// Discovers valid soundpack directory names inside `base_dir` (subdirectories with `config.json`).
pub fn discover_soundpacks(base_dir: &Path) -> Vec<String> {
    let Ok(entries) = fs::read_dir(base_dir) else {
        return Vec::new();
    };
    let mut packs = Vec::new();
    for entry in entries.flatten() {
        let name = entry.file_name();
        let Some(name_str) = name.to_str() else {
            continue;
        };
        if name_str.is_empty() || name_str.starts_with('.') {
            continue;
        }
        let path = entry.path();
        if path.is_dir() && pack_has_config(&path) {
            packs.push(name_str.to_owned());
        }
    }
    packs.sort_by(|a, b| {
        a.to_ascii_lowercase()
            .cmp(&b.to_ascii_lowercase())
            .then_with(|| a.cmp(b))
    });
    packs.dedup();
    packs
}

/// Discovers installed soundpacks and ensures requested fallback/current names remain selectable.
pub fn discover_soundpacks_with_fallback(base_dir: &Path, ensure_names: &[&str]) -> Vec<String> {
    let mut packs = discover_soundpacks(base_dir);
    for &name in ensure_names {
        let trimmed = name.trim();
        if trimmed.is_empty()
            || trimmed.contains('/')
            || trimmed.contains('\\')
            || trimmed == "."
            || trimmed == ".."
        {
            continue;
        }
        if !packs.iter().any(|existing| existing == trimmed) {
            packs.push(trimmed.to_owned());
        }
    }
    packs.sort_by(|a, b| {
        a.to_ascii_lowercase()
            .cmp(&b.to_ascii_lowercase())
            .then_with(|| a.cmp(b))
    });
    packs
}

/// Loads and decodes a soundpack off the RT thread into a deduplicated, O(1)-indexed `SampleBank`.
pub fn load_soundpack(pack_dir: &Path, pack_name: &str) -> Result<LoadedPack, String> {
    let config_path = pack_dir.join("config.json");
    if !config_path.is_file() {
        return Err(format!("missing {}", config_path.display()));
    }

    let raw_json = fs::read_to_string(&config_path)
        .map_err(|err| format!("failed to read {}: {err}", config_path.display()))?;
    let parsed: PackConfigJson = serde_json::from_str(&raw_json)
        .map_err(|err| format!("invalid JSON in {}: {err}", config_path.display()))?;

    let mut clips: Vec<DecodedClip> = Vec::new();
    let mut clip_cache: HashMap<PathBuf, Option<u16>> = HashMap::new();
    let mut tracked_files: Vec<PathBuf> = Vec::new();
    let mut skipped_clips: usize = 0;

    let mut resolve_clip = |raw_name: &str| -> Option<u16> {
        let rel = match validate_clip_relpath(raw_name) {
            Ok(p) => p,
            Err(_) => {
                skipped_clips += 1;
                return None;
            }
        };
        if let Some(&cached) = clip_cache.get(&rel) {
            return cached;
        }
        let full_path = pack_dir.join(&rel);
        tracked_files.push(full_path.clone());

        if clips.len() >= MAX_UNIQUE_CLIPS {
            skipped_clips += 1;
            clip_cache.insert(rel, None);
            return None;
        }

        match decode_audio_file(&full_path) {
            Ok(decoded) => {
                let idx = clips.len() as u16;
                clips.push(decoded);
                clip_cache.insert(rel, Some(idx));
                Some(idx)
            }
            Err(_) => {
                skipped_clips += 1;
                clip_cache.insert(rel, None);
                None
            }
        }
    };

    let mut defaults: Vec<u16> = Vec::with_capacity(parsed.defaults.len());
    for filename in &parsed.defaults {
        if let Some(idx) = resolve_clip(filename) {
            defaults.push(idx);
        }
    }

    let mut mappings = [UNMAPPED_CLIP; EVDEV_TABLE_LEN];
    let mut sorted_mappings: Vec<(u16, &String)> = parsed
        .mappings
        .iter()
        .filter_map(|(k, v)| {
            let code = k.trim().parse::<u16>().ok()?;
            if (code as usize) < EVDEV_TABLE_LEN {
                Some((code, v))
            } else {
                None
            }
        })
        .collect();
    sorted_mappings.sort_unstable_by_key(|&(code, _)| code);

    for (code, filename) in sorted_mappings {
        if let Some(idx) = resolve_clip(filename) {
            mappings[code as usize] = idx;
        }
    }

    if clips.is_empty() {
        return Err(format!(
            "no playable audio clips found in {}",
            pack_dir.display()
        ));
    }

    tracked_files.sort();
    tracked_files.dedup();
    let signature = compute_pack_signature(pack_dir, &tracked_files);

    let bank = Box::new(SampleBank {
        pack_name: pack_name.to_owned().into_boxed_str(),
        clips: clips.into_boxed_slice(),
        mappings,
        defaults: defaults.into_boxed_slice(),
    });

    let tracker = PackTracker {
        pack_dir: pack_dir.to_path_buf(),
        pack_name: pack_name.to_owned(),
        tracked_files,
        signature,
    };

    Ok(LoadedPack {
        bank,
        tracker,
        skipped_clips,
    })
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::sync::atomic::{AtomicU64, Ordering};

    static TEST_COUNTER: AtomicU64 = AtomicU64::new(0);

    struct TempDir {
        path: PathBuf,
    }

    impl TempDir {
        fn new(label: &str) -> Self {
            let n = TEST_COUNTER.fetch_add(1, Ordering::Relaxed);
            let path = std::env::temp_dir().join(format!(
                "dusky_click_test_{label}_{}_{}",
                std::process::id(),
                n
            ));
            let _ = fs::remove_dir_all(&path);
            fs::create_dir_all(&path).expect("create temp test dir");
            Self { path }
        }
    }

    impl Drop for TempDir {
        fn drop(&mut self) {
            let _ = fs::remove_dir_all(&self.path);
        }
    }

    fn write_wav(path: &Path, format_tag: u16, channels: u16, sample_rate: u32, bits: u16, data: &[u8]) {
        let block_align = channels * (bits / 8);
        let byte_rate = sample_rate * u32::from(block_align);
        let riff_size = 36u32 + data.len() as u32;

        let mut buf = Vec::with_capacity(44 + data.len());
        buf.extend_from_slice(b"RIFF");
        buf.extend_from_slice(&riff_size.to_le_bytes());
        buf.extend_from_slice(b"WAVE");
        buf.extend_from_slice(b"fmt ");
        buf.extend_from_slice(&16u32.to_le_bytes());
        buf.extend_from_slice(&format_tag.to_le_bytes());
        buf.extend_from_slice(&channels.to_le_bytes());
        buf.extend_from_slice(&sample_rate.to_le_bytes());
        buf.extend_from_slice(&byte_rate.to_le_bytes());
        buf.extend_from_slice(&block_align.to_le_bytes());
        buf.extend_from_slice(&bits.to_le_bytes());
        buf.extend_from_slice(b"data");
        buf.extend_from_slice(&(data.len() as u32).to_le_bytes());
        buf.extend_from_slice(data);
        fs::write(path, buf).expect("write test wav");
    }

    #[test]
    fn decodes_16_24_32_int_and_32_float_wavs_with_dedup_and_signature() {
        let dir = TempDir::new("wav_formats");

        // 16-bit mono PCM @ 44100 Hz (4 frames)
        let mut pcm16 = Vec::new();
        for &s in &[0i16, 16384, -16384, 32767] {
            pcm16.extend_from_slice(&s.to_le_bytes());
        }
        write_wav(&dir.path.join("k16.wav"), 1, 1, 44_100, 16, &pcm16);

        // 24-bit stereo PCM @ 48000 Hz (2 frames)
        let mut pcm24 = Vec::new();
        for &(l, r) in &[(4_194_304i32, -4_194_304i32), (2_097_152, 0)] {
            pcm24.extend_from_slice(&l.to_le_bytes()[..3]);
            pcm24.extend_from_slice(&r.to_le_bytes()[..3]);
        }
        write_wav(&dir.path.join("k24.wav"), 1, 2, 48_000, 24, &pcm24);

        // 32-bit stereo PCM @ 44100 Hz (matching audio_pack_1 format)
        let mut pcm32 = Vec::new();
        for &(l, r) in &[(i32::MAX / 2, -(i32::MAX / 2)), (0, i32::MAX / 4)] {
            pcm32.extend_from_slice(&l.to_le_bytes());
            pcm32.extend_from_slice(&r.to_le_bytes());
        }
        write_wav(&dir.path.join("k32.wav"), 1, 2, 44_100, 32, &pcm32);

        // 32-bit IEEE float stereo @ 96000 Hz (2 frames)
        let mut f32_data = Vec::new();
        for &(l, r) in &[(0.5_f32, -0.5_f32), (0.25, -0.25)] {
            f32_data.extend_from_slice(&l.to_le_bytes());
            f32_data.extend_from_slice(&r.to_le_bytes());
        }
        write_wav(&dir.path.join("kf32.wav"), 3, 2, 96_000, 32, &f32_data);

        let cfg_json = r#"{
            "defaults": ["k16.wav", "k32.wav"],
            "mappings": {
                "30": "k16.wav",
                "57": "k24.wav",
                "28": "k32.wav",
                "272": "kf32.wav",
                "9999": "k16.wav",
                "bad": "k16.wav"
            }
        }"#;
        fs::write(dir.path.join("config.json"), cfg_json).expect("write config.json");

        let loaded = load_soundpack(&dir.path, "test_pack").expect("load valid pack");
        assert_eq!(loaded.skipped_clips, 0);
        // k16 and k32 appear in both defaults and mappings, so unique clips == 4.
        assert_eq!(loaded.bank.unique_clip_count(), 4);
        assert_eq!(loaded.bank.defaults.len(), 2);
        assert_eq!(loaded.bank.mapped_key_count(), 4);

        let c16 = loaded.bank.clip_for_keycode(30).expect("key 30 mapped");
        assert_eq!(c16.channels, 1);
        assert_eq!(c16.frame_count(), 4);
        assert_eq!(c16.sample_rate, 44_100);
        assert!((c16.sample_mono(1) - 0.5).abs() < 0.01);

        let c24 = loaded.bank.clip_for_keycode(57).expect("space mapped");
        assert!(c24.is_stereo());
        assert_eq!(c24.frame_count(), 2);
        assert!((c24.sample_stereo(0).0 - 0.5).abs() < 0.01);

        let c32 = loaded.bank.clip_for_keycode(28).expect("enter mapped");
        assert!(c32.is_stereo());
        assert_eq!(c32.sample_rate, 44_100);
        assert!((c32.sample_stereo(0).0 - 0.5).abs() < 0.01);

        let cf32 = loaded.bank.clip_for_keycode(272).expect("BTN_LEFT mapped");
        assert!(cf32.is_stereo());
        assert_eq!(cf32.sample_rate, 96_000);
        assert!((cf32.sample_stereo(0).0 - 0.5).abs() < 1e-6);

        assert!(loaded.tracker.is_unchanged(&dir.path, "test_pack"));
        assert!(!loaded.tracker.is_unchanged(&dir.path, "other_pack"));

        // Modifying a clip file must invalidate the signature.
        write_wav(&dir.path.join("k16.wav"), 1, 1, 44_100, 16, &[0u8; 16]);
        assert!(!loaded.tracker.is_unchanged(&dir.path, "test_pack"));
    }

    #[test]
    fn rejects_traversal_zero_frame_and_missing_packs() {
        let dir = TempDir::new("invalid_pack");
        assert!(load_soundpack(&dir.path, "missing").is_err());

        // 0-frame WAV
        write_wav(&dir.path.join("empty.wav"), 1, 1, 44_100, 16, &[]);
        let cfg_json = r#"{
            "defaults": ["../outside.wav", "/etc/passwd", "empty.wav"],
            "mappings": {"30": "../../nope.wav"}
        }"#;
        fs::write(dir.path.join("config.json"), cfg_json).expect("write config.json");

        assert!(load_soundpack(&dir.path, "bad_pack").is_err());
    }

    #[test]
    fn discovers_only_valid_pack_directories() {
        let root = TempDir::new("discover");
        fs::create_dir_all(root.path.join("pack_b")).unwrap();
        fs::write(root.path.join("pack_b/config.json"), "{}").unwrap();
        fs::create_dir_all(root.path.join("pack_a")).unwrap();
        fs::write(root.path.join("pack_a/config.json"), "{}").unwrap();
        fs::create_dir_all(root.path.join("not_a_pack")).unwrap();
        fs::create_dir_all(root.path.join(".hidden")).unwrap();
        fs::write(root.path.join(".hidden/config.json"), "{}").unwrap();

        let found = discover_soundpacks(&root.path);
        assert_eq!(found, vec!["pack_a".to_owned(), "pack_b".to_owned()]);

        let with_default =
            discover_soundpacks_with_fallback(&root.path, &["audio_pack_1", "pack_a"]);
        assert_eq!(
            with_default,
            vec![
                "audio_pack_1".to_owned(),
                "pack_a".to_owned(),
                "pack_b".to_owned()
            ]
        );
    }
}
