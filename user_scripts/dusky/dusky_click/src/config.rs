use std::env;
use std::ffi::CStr;
use std::fs::{self, File, OpenOptions};
use std::io::Write;
use std::os::unix::io::AsRawFd;
use std::path::{Path, PathBuf};

use serde::{Deserialize, Serialize};

use crate::dsp::{AudioMode, DspParams, MAX_VOICES, PresetId};

pub const DEFAULT_SOUNDPACK: &str = "audio_pack_1";
pub const MIN_IDLE_SUSPEND_MS: u32 = 250;
pub const MAX_IDLE_SUSPEND_MS: u32 = 600_000;

#[derive(Debug, Clone, Default, PartialEq, Serialize, Deserialize)]
#[serde(default)]
pub struct Config {
    pub audio: AudioConfig,
    pub synthesis: SynthesisConfig,
    pub devices: DevicesConfig,
    pub general: GeneralConfig,
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
#[serde(default)]
pub struct AudioConfig {
    pub mode: String,
    pub soundpack: String,
    pub soundpack_dir: String,
    pub preset: String,
    pub volume: f32,
    pub sample_rate: u32,
    pub buffer_size: u32,
    pub max_voices: usize,
    pub stereo_width: f32,
    pub idle_suspend_ms: u32,
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
#[serde(default)]
pub struct SynthesisConfig {
    pub enable_key_release: bool,
    pub release_volume: f32,
    pub randomization: f32,
    pub stabilizer_depth: f32,
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
#[serde(default)]
pub struct DevicesConfig {
    pub enable_trackpad_sounds: bool,
    pub auto_detect_touchpads: bool,
    pub enable_mouse_sounds: bool,
    pub excluded_keywords: Vec<String>,
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
#[serde(default)]
pub struct GeneralConfig {
    pub state_file: String,
    pub notifications: bool,
    pub debug: bool,
}

impl Default for AudioConfig {
    fn default() -> Self {
        Self {
            mode: AudioMode::Soundpack.as_str().to_owned(),
            soundpack: DEFAULT_SOUNDPACK.to_owned(),
            soundpack_dir: String::new(),
            preset: PresetId::ThockyLinear.as_str().to_owned(),
            volume: 0.85,
            sample_rate: 0,
            buffer_size: 128,
            max_voices: MAX_VOICES,
            stereo_width: 0.35,
            idle_suspend_ms: 0,
        }
    }
}

impl Default for SynthesisConfig {
    fn default() -> Self {
        Self {
            enable_key_release: true,
            release_volume: 0.35,
            randomization: 0.50,
            stabilizer_depth: 1.00,
        }
    }
}

impl Default for DevicesConfig {
    fn default() -> Self {
        Self {
            enable_trackpad_sounds: false,
            auto_detect_touchpads: true,
            enable_mouse_sounds: false,
            excluded_keywords: vec![
                "touchpad".to_owned(),
                "trackpad".to_owned(),
                "glidepoint".to_owned(),
                "magic trackpad".to_owned(),
                "clickpad".to_owned(),
            ],
        }
    }
}

impl Default for GeneralConfig {
    fn default() -> Self {
        Self {
            state_file: String::new(),
            notifications: true,
            debug: false,
        }
    }
}

pub fn user_home_dir() -> Result<PathBuf, String> {
    if let Some(home) = env::var_os("HOME")
        && !home.is_empty()
    {
        return Ok(PathBuf::from(home));
    }

    let uid = unsafe { libc::getuid() };
    let pw = unsafe { libc::getpwuid(uid) };
    if !pw.is_null() {
        let dir_ptr = unsafe { (*pw).pw_dir };
        if !dir_ptr.is_null() {
            let dir = unsafe { CStr::from_ptr(dir_ptr) }.to_string_lossy();
            if !dir.is_empty() {
                return Ok(PathBuf::from(dir.into_owned()));
            }
        }
    }

    Err("Could not determine user home directory from HOME or passwd".to_owned())
}

pub fn xdg_config_home() -> Result<PathBuf, String> {
    if let Some(dir) = env::var_os("XDG_CONFIG_HOME")
        && !dir.is_empty()
    {
        return Ok(PathBuf::from(dir));
    }
    Ok(user_home_dir()?.join(".config"))
}

pub fn xdg_runtime_dir() -> PathBuf {
    if let Some(dir) = env::var_os("XDG_RUNTIME_DIR")
        && !dir.is_empty()
    {
        return PathBuf::from(dir);
    }
    let uid = unsafe { libc::getuid() };
    PathBuf::from(format!("/run/user/{uid}"))
}

pub fn default_config_path() -> Result<PathBuf, String> {
    Ok(xdg_config_home()?.join("dusky").join("click").join("config.toml"))
}

pub fn default_state_path() -> Result<PathBuf, String> {
    Ok(xdg_config_home()?.join("dusky").join("settings").join("dusky_click"))
}

pub fn default_soundpack_dir() -> Result<PathBuf, String> {
    Ok(xdg_config_home()?.join("dusky_click"))
}

pub fn runtime_lock_path() -> PathBuf {
    xdg_runtime_dir().join("dusky_click.lock")
}

pub fn runtime_pid_path() -> PathBuf {
    xdg_runtime_dir().join("dusky_click.pid")
}

pub fn expand_tilde(raw: &str) -> Result<PathBuf, String> {
    if raw == "~" {
        return user_home_dir();
    }
    if let Some(rest) = raw.strip_prefix("~/") {
        return Ok(user_home_dir()?.join(rest));
    }
    Ok(PathBuf::from(raw))
}

pub fn is_valid_soundpack_name(name: &str) -> bool {
    let trimmed = name.trim();
    !trimmed.is_empty()
        && trimmed != "."
        && trimmed != ".."
        && !trimmed.contains('/')
        && !trimmed.contains('\\')
        && !trimmed.contains('\0')
}

fn sanitize_soundpack_name(raw: &str) -> String {
    let trimmed = raw.trim();
    if is_valid_soundpack_name(trimmed) {
        trimmed.to_owned()
    } else {
        DEFAULT_SOUNDPACK.to_owned()
    }
}

fn clamp_finite(value: f32, min: f32, max: f32, fallback: f32) -> f32 {
    if value.is_finite() {
        value.clamp(min, max)
    } else {
        fallback
    }
}

fn toml_quote(value: &str) -> String {
    toml::Value::String(value.to_owned()).to_string()
}

struct ConfigFileLock {
    file: File,
}

impl ConfigFileLock {
    fn acquire(parent: &Path) -> Result<Self, String> {
        fs::create_dir_all(parent)
            .map_err(|err| format!("Failed to create {}: {err}", parent.display()))?;

        let lock_path = parent.join(".config.toml.lock");
        let file = OpenOptions::new()
            .create(true)
            .write(true)
            .truncate(false)
            .open(&lock_path)
            .map_err(|err| format!("Failed to open config lock {}: {err}", lock_path.display()))?;

        let rc = unsafe { libc::flock(file.as_raw_fd(), libc::LOCK_EX) };
        if rc != 0 {
            return Err(format!(
                "Failed to acquire lock on {}: {}",
                lock_path.display(),
                std::io::Error::last_os_error()
            ));
        }

        Ok(Self { file })
    }
}

impl Drop for ConfigFileLock {
    fn drop(&mut self) {
        let _ = unsafe { libc::flock(self.file.as_raw_fd(), libc::LOCK_UN) };
    }
}

impl Config {
    pub fn sanitize(&mut self) {
        let mode = AudioMode::from_name(&self.audio.mode).unwrap_or(AudioMode::Soundpack);
        self.audio.mode = mode.as_str().to_owned();
        self.audio.soundpack = sanitize_soundpack_name(&self.audio.soundpack);
        self.audio.soundpack_dir = self.audio.soundpack_dir.trim().to_owned();

        let preset = PresetId::from_name(&self.audio.preset).unwrap_or(PresetId::ThockyLinear);
        self.audio.preset = preset.as_str().to_owned();
        self.audio.volume = clamp_finite(self.audio.volume, 0.05, 1.50, 0.85);
        if self.audio.sample_rate != 0 {
            self.audio.sample_rate = self.audio.sample_rate.clamp(8_000, 192_000);
        }
        self.audio.buffer_size = self.audio.buffer_size.clamp(32, 2048);
        self.audio.max_voices = self.audio.max_voices.clamp(1, MAX_VOICES);
        self.audio.stereo_width = clamp_finite(self.audio.stereo_width, 0.0, 1.0, 0.35);
        if self.audio.idle_suspend_ms != 0 {
            self.audio.idle_suspend_ms = self
                .audio
                .idle_suspend_ms
                .clamp(MIN_IDLE_SUSPEND_MS, MAX_IDLE_SUSPEND_MS);
        }

        self.synthesis.release_volume =
            clamp_finite(self.synthesis.release_volume, 0.10, 0.80, 0.35);
        self.synthesis.randomization =
            clamp_finite(self.synthesis.randomization, 0.0, 1.0, 0.50);
        self.synthesis.stabilizer_depth =
            clamp_finite(self.synthesis.stabilizer_depth, 0.50, 1.50, 1.00);

        let mut cleaned_keywords = Vec::with_capacity(self.devices.excluded_keywords.len());
        for kw in &self.devices.excluded_keywords {
            let trimmed = kw.trim();
            if trimmed.is_empty() {
                continue;
            }
            if !cleaned_keywords
                .iter()
                .any(|existing: &String| existing.eq_ignore_ascii_case(trimmed))
            {
                cleaned_keywords.push(trimmed.to_owned());
            }
        }
        self.devices.excluded_keywords = cleaned_keywords;
        self.general.state_file = self.general.state_file.trim().to_owned();
    }

    pub fn load_or_default(path: &Path) -> Result<Self, String> {
        if !path.exists() {
            let mut cfg = Self::default();
            cfg.sanitize();
            return Ok(cfg);
        }
        Self::load(path)
    }

    pub fn load(path: &Path) -> Result<Self, String> {
        let content = fs::read_to_string(path)
            .map_err(|err| format!("Failed to read {}: {err}", path.display()))?;
        let mut cfg: Self = toml::from_str(&content)
            .map_err(|err| format!("Failed to parse {}: {err}", path.display()))?;
        cfg.sanitize();
        Ok(cfg)
    }

    pub fn ensure_file_exists(path: &Path) -> Result<(), String> {
        if path.exists() {
            return Ok(());
        }
        let parent = path
            .parent()
            .ok_or_else(|| format!("Invalid config path: {}", path.display()))?;
        let _lock = ConfigFileLock::acquire(parent)?;
        if path.exists() {
            return Ok(());
        }
        Self::default().write_atomic_unlocked(path, parent)
    }

    pub fn render_commented_toml(&self) -> String {
        let mut sanitized = self.clone();
        sanitized.sanitize();

        let keywords_toml = sanitized
            .devices
            .excluded_keywords
            .iter()
            .map(|k| toml_quote(k))
            .collect::<Vec<_>>()
            .join(", ");

        format!(
            "# Dusky Click — Native Dual-Mode Keyboard Sound Engine Configuration\n\
             # Location: $XDG_CONFIG_HOME/dusky/click/config.toml (default: ~/.config/dusky/click/config.toml)\n\
             # Changes apply live via `dusky_click reload` (SIGHUP) or automatically from `dusky_click tui`.\n\
             \n\
             [audio]\n\
             # Audio engine mode:\n\
             #   \"soundpack\"  — Native .wav/.ogg sample packs with automatic procedural fallback (default)\n\
             #   \"procedural\" — Zero-asset 4-layer procedural mechanical switch synthesizer\n\
             mode = {mode}\n\
             \n\
             # Active soundpack directory name inside soundpack_dir (default: \"audio_pack_1\").\n\
             # If the pack is missing or unreadable (e.g. on a fresh ISO), falls back gracefully to procedural DSP.\n\
             soundpack = {soundpack}\n\
             \n\
             # Optional override directory containing soundpacks (<soundpack_dir>/<soundpack>/config.json).\n\
             # Leave empty (\"\") to dynamically use $XDG_CONFIG_HOME/dusky_click (~/.config/dusky_click).\n\
             soundpack_dir = {soundpack_dir}\n\
             \n\
             # Procedural sound profile (active in \"procedural\" mode and as automatic ISO fallback):\n\
             #   \"thocky_linear\"  — Deep PBT gasket-mount linear thock (default)\n\
             #   \"creamy_tactile\" — Marbly, resonant lubed tactile\n\
             #   \"crisp_clicky\"   — Sharp click-bar mechanical snap\n\
             #   \"typewriter\"     — Vintage mechanical hammer with subtle steel ring\n\
             #   \"minimal_tick\"   — Ultra-short, low-fatigue precision tick\n\
             #   \"silent_tactile\" — Dampened O-ring / quiet studio tactile thud\n\
             preset = {preset}\n\
             \n\
             # Master output gain (0.05 to 1.50). Soft-clipping prevents harsh distortion.\n\
             volume = {volume:.2}\n\
             \n\
             # Preferred PipeWire sample rate in Hz (0 = auto-match PipeWire graph rate to avoid resampling,\n\
             # or an explicit hint such as 44100, 48000, 96000).\n\
             sample_rate = {sample_rate}\n\
             \n\
             # Requested PipeWire buffer quantum in samples (64, 128, 256, 512).\n\
             # 128 @ 48 kHz = ~2.7 ms latency. Raise to 256 if you hear crackles.\n\
             buffer_size = {buffer_size}\n\
             \n\
             # Maximum simultaneous voices (8 to 32).\n\
             max_voices = {max_voices}\n\
             \n\
             # Stereo spatialization across keyboard columns (0.0 = native/mono, 1.0 = wide).\n\
             stereo_width = {stereo_width:.2}\n\
             \n\
             # Optional idle stream suspension timeout in milliseconds:\n\
             #   0        = keep stream warm for zero wake latency (default)\n\
             #   250..    = suspend stream after inactivity (clamped to >= 250 ms)\n\
             idle_suspend_ms = {idle_suspend_ms}\n\
             \n\
             [synthesis]\n\
             # Synthesize softer key-up top-out sounds on EV_KEY release (value == 0).\n\
             # Applies in procedural mode (and procedural fallback); ignored in active soundpack mode.\n\
             enable_key_release = {enable_key_release}\n\
             \n\
             # Relative volume scale for key-up release sounds (0.10 to 0.80).\n\
             release_volume = {release_volume:.2}\n\
             \n\
             # Per-keystroke micro-randomization intensity (0.00 to 1.00).\n\
             # Full pitch/timbre/gain variation in procedural mode; subtle gain/pitch jitter in soundpack mode.\n\
             randomization = {randomization:.2}\n\
             \n\
             # Acoustic depth scaling for stabilized keys like Spacebar, Enter, and Backspace (0.50 to 1.50).\n\
             # Applies in procedural mode (and procedural fallback).\n\
             stabilizer_depth = {stabilizer_depth:.2}\n\
             \n\
             [devices]\n\
             # Allow touchpad/trackpad click events to trigger sounds (default: false).\n\
             enable_trackpad_sounds = {enable_trackpad_sounds}\n\
             \n\
             # Automatically detect and exclude touchpads via libudev tags and multitouch+finger capabilities.\n\
             # Only active when enable_trackpad_sounds is false.\n\
             auto_detect_touchpads = {auto_detect_touchpads}\n\
             \n\
             # Play mouse button sounds (default: false).\n\
             # In soundpack mode, uses mapped button clips first and falls back to procedural micro-switch clicks.\n\
             enable_mouse_sounds = {enable_mouse_sounds}\n\
             \n\
             # Case-insensitive substring blacklist matched against evdev device names.\n\
             # Active when enable_trackpad_sounds is false.\n\
             excluded_keywords = [{keywords}]\n\
             \n\
             [general]\n\
             # Optional override path for the True/False state file.\n\
             # Leave empty (\"\") to dynamically use $XDG_CONFIG_HOME/dusky/settings/dusky_click.\n\
             state_file = {state_file}\n\
             \n\
             # Send desktop notifications via notify-send on enable/disable toggles.\n\
             notifications = {notifications}\n\
             \n\
             # Print per-keypress dispatch latency measurements to stdout in `dusky_click run`.\n\
             debug = {debug}\n",
            mode = toml_quote(&sanitized.audio.mode),
            soundpack = toml_quote(&sanitized.audio.soundpack),
            soundpack_dir = toml_quote(&sanitized.audio.soundpack_dir),
            preset = toml_quote(&sanitized.audio.preset),
            volume = sanitized.audio.volume,
            sample_rate = sanitized.audio.sample_rate,
            buffer_size = sanitized.audio.buffer_size,
            max_voices = sanitized.audio.max_voices,
            stereo_width = sanitized.audio.stereo_width,
            idle_suspend_ms = sanitized.audio.idle_suspend_ms,
            enable_key_release = sanitized.synthesis.enable_key_release,
            release_volume = sanitized.synthesis.release_volume,
            randomization = sanitized.synthesis.randomization,
            stabilizer_depth = sanitized.synthesis.stabilizer_depth,
            enable_trackpad_sounds = sanitized.devices.enable_trackpad_sounds,
            auto_detect_touchpads = sanitized.devices.auto_detect_touchpads,
            enable_mouse_sounds = sanitized.devices.enable_mouse_sounds,
            keywords = keywords_toml,
            state_file = toml_quote(&sanitized.general.state_file),
            notifications = sanitized.general.notifications,
            debug = sanitized.general.debug,
        )
    }

    fn write_atomic_unlocked(&self, path: &Path, parent: &Path) -> Result<(), String> {
        let rendered = self.render_commented_toml();
        let pid = std::process::id();
        let file_name = path
            .file_name()
            .and_then(|n| n.to_str())
            .unwrap_or("config.toml");
        let tmp_path = parent.join(format!(".{file_name}.{pid}.tmp"));

        let write_result = (|| -> Result<(), String> {
            let mut tmp = OpenOptions::new()
                .create(true)
                .write(true)
                .truncate(true)
                .open(&tmp_path)
                .map_err(|err| format!("Failed to create temp config {}: {err}", tmp_path.display()))?;
            tmp.write_all(rendered.as_bytes())
                .map_err(|err| format!("Failed to write temp config {}: {err}", tmp_path.display()))?;
            tmp.sync_all()
                .map_err(|err| format!("Failed to sync temp config {}: {err}", tmp_path.display()))?;
            drop(tmp);
            fs::rename(&tmp_path, path)
                .map_err(|err| format!("Failed to replace {}: {err}", path.display()))?;
            Ok(())
        })();

        if write_result.is_err() {
            let _ = fs::remove_file(&tmp_path);
        }

        write_result
    }

    pub fn save_atomic(&self, path: &Path) -> Result<(), String> {
        let parent = path
            .parent()
            .ok_or_else(|| format!("Invalid config path: {}", path.display()))?;
        let _lock = ConfigFileLock::acquire(parent)?;
        self.write_atomic_unlocked(path, parent)
    }

    pub fn effective_state_path(&self) -> Result<PathBuf, String> {
        let trimmed = self.general.state_file.trim();
        if trimmed.is_empty() {
            default_state_path()
        } else {
            expand_tilde(trimmed)
        }
    }

    pub fn effective_soundpack_dir(&self) -> Result<PathBuf, String> {
        let trimmed = self.audio.soundpack_dir.trim();
        if trimmed.is_empty() {
            default_soundpack_dir()
        } else {
            expand_tilde(trimmed)
        }
    }

    pub fn effective_soundpack_path(&self) -> Result<PathBuf, String> {
        let pack = sanitize_soundpack_name(&self.audio.soundpack);
        Ok(self.effective_soundpack_dir()?.join(pack))
    }

    pub fn audio_mode(&self) -> AudioMode {
        AudioMode::from_name(&self.audio.mode).unwrap_or(AudioMode::Soundpack)
    }

    pub fn preset_id(&self) -> PresetId {
        PresetId::from_name(&self.audio.preset).unwrap_or(PresetId::ThockyLinear)
    }

    pub fn to_dsp_params(&self) -> DspParams {
        DspParams {
            mode: self.audio_mode(),
            preset: self.preset_id(),
            volume: self.audio.volume,
            max_voices: self.audio.max_voices.clamp(1, MAX_VOICES) as u8,
            stereo_width: self.audio.stereo_width,
            enable_key_release: self.synthesis.enable_key_release,
            release_volume: self.synthesis.release_volume,
            randomization: self.synthesis.randomization,
            stabilizer_depth: self.synthesis.stabilizer_depth,
        }
    }

    pub fn stream_format_changed(&self, other: &Self) -> bool {
        self.audio.sample_rate != other.audio.sample_rate
            || self.audio.buffer_size != other.audio.buffer_size
    }

    pub fn soundpack_config_changed(&self, other: &Self) -> bool {
        self.audio_mode() != other.audio_mode()
            || self.audio.soundpack != other.audio.soundpack
            || self.audio.soundpack_dir != other.audio.soundpack_dir
    }

    pub fn device_filters_changed(&self, other: &Self) -> bool {
        self.devices.enable_trackpad_sounds != other.devices.enable_trackpad_sounds
            || self.devices.auto_detect_touchpads != other.devices.auto_detect_touchpads
            || self.devices.enable_mouse_sounds != other.devices.enable_mouse_sounds
            || self.devices.excluded_keywords != other.devices.excluded_keywords
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn round_trip_commented_toml() {
        let mut cfg = Config::default();
        cfg.audio.mode = "procedural".to_owned();
        cfg.audio.soundpack = "cherry_blue".to_owned();
        cfg.audio.soundpack_dir = "~/custom_packs".to_owned();
        cfg.audio.preset = "typewriter".to_owned();
        cfg.audio.volume = 1.15;
        cfg.audio.sample_rate = 0;
        cfg.audio.idle_suspend_ms = 500;
        cfg.devices.enable_mouse_sounds = true;
        cfg.devices.excluded_keywords.push("custom pad".to_owned());
        cfg.general.notifications = false;

        let serialized = cfg.render_commented_toml();
        assert!(serialized.contains("# Dusky Click"));
        let mut parsed: Config = toml::from_str(&serialized).expect("valid rendered TOML");
        parsed.sanitize();
        assert_eq!(parsed, cfg);
    }

    #[test]
    fn legacy_config_without_dual_mode_fields_defaults_cleanly() {
        let legacy = r#"
[audio]
preset = "creamy_tactile"
volume = 0.75
"#;
        let mut parsed: Config = toml::from_str(legacy).expect("valid legacy TOML");
        parsed.sanitize();
        assert_eq!(parsed.audio_mode(), AudioMode::Soundpack);
        assert_eq!(parsed.audio.soundpack, DEFAULT_SOUNDPACK);
        assert_eq!(parsed.audio.soundpack_dir, "");
        assert_eq!(parsed.audio.preset, "creamy_tactile");
        assert!((parsed.audio.volume - 0.75).abs() < 1e-6);
    }

    #[test]
    fn sanitize_clamps_out_of_range_values_and_rejects_bad_pack_names() {
        let mut cfg = Config::default();
        cfg.audio.mode = "unknown_mode".to_owned();
        cfg.audio.soundpack = "../escape".to_owned();
        cfg.audio.soundpack_dir = "  ~/packs  ".to_owned();
        cfg.audio.preset = "nonexistent_preset".to_owned();
        cfg.audio.volume = 99.0;
        cfg.audio.sample_rate = 100;
        cfg.audio.buffer_size = 4;
        cfg.audio.max_voices = 999;
        cfg.audio.stereo_width = -1.0;
        cfg.audio.idle_suspend_ms = 50;
        cfg.synthesis.release_volume = 5.0;
        cfg.synthesis.randomization = f32::NAN;
        cfg.devices.excluded_keywords = vec![
            "  Touchpad ".to_owned(),
            "touchpad".to_owned(),
            "".to_owned(),
        ];

        cfg.sanitize();
        assert_eq!(cfg.audio.mode, "soundpack");
        assert_eq!(cfg.audio.soundpack, DEFAULT_SOUNDPACK);
        assert_eq!(cfg.audio.soundpack_dir, "~/packs");
        assert_eq!(cfg.audio.preset, "thocky_linear");
        assert!((cfg.audio.volume - 1.50).abs() < 1e-6);
        assert_eq!(cfg.audio.sample_rate, 8_000);
        assert_eq!(cfg.audio.buffer_size, 32);
        assert_eq!(cfg.audio.max_voices, MAX_VOICES);
        assert!((cfg.audio.stereo_width - 0.0).abs() < 1e-6);
        assert_eq!(cfg.audio.idle_suspend_ms, MIN_IDLE_SUSPEND_MS);
        assert!((cfg.synthesis.release_volume - 0.80).abs() < 1e-6);
        assert!((cfg.synthesis.randomization - 0.50).abs() < 1e-6);
        assert_eq!(cfg.devices.excluded_keywords, vec!["Touchpad".to_owned()]);

        cfg.audio.soundpack = "nested/pack".to_owned();
        cfg.audio.sample_rate = 0;
        cfg.audio.idle_suspend_ms = 0;
        cfg.sanitize();
        assert_eq!(cfg.audio.soundpack, DEFAULT_SOUNDPACK);
        assert_eq!(cfg.audio.sample_rate, 0);
        assert_eq!(cfg.audio.idle_suspend_ms, 0);
    }
}
