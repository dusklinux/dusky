//! Configuration schema, XDG/runtime path discovery, atomic JSON persistence,
//! and unknown-key preservation.

use serde_json::{Map, Number, Value};
use std::env;
use std::fs::{self, File};
use std::io::Write;
use std::os::unix::fs::PermissionsExt;
use std::path::{Path, PathBuf};
use std::sync::atomic::{AtomicU64, Ordering};

/// Application identifier used for lock files, sockets, and logs.
pub const APP_NAME: &str = "dusky_waves";

/// Default `zwlr_layer_shell_v1` namespace matched by Hyprland blur rules.
pub const DEFAULT_LAYER_NAMESPACE: &str = "dusky-waves";

/// Maximum supported frequency band count across Cava, DSP, and shader uniforms.
pub const MAX_BARS: usize = 256;

static ATOMIC_WRITE_SEQ: AtomicU64 = AtomicU64::new(0);

/// All canonical configuration keys owned by [`Config`].
const KNOWN_KEYS: &[&str] = &[
    "version",
    "enabled",
    "monitors",
    "layer",
    "position",
    "style",
    "bars",
    "fps",
    "height_pct",
    "smoothing",
    "gain",
    "mirror",
    "shape_rounded",
    "peak_caps",
    "thickness",
    "bloom",
    "inner_glow",
    "specular_shine",
    "stardust",
    "idle_wave",
    "fade_direction",
    "fade_amount",
    "glass_blur",
    "segments_count",
    "cava_noise_reduction",
    "cava_lower_freq",
    "cava_upper_freq",
    "cava_source",
    "gpu_acceleration",
];

/// Screen edge anchoring mode for linear visualizers.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Hash)]
pub enum Position {
    Top,
    Center,
    Bottom,
}

impl Position {
    /// All supported positions in canonical order.
    pub const ALL: [Self; 3] = [Self::Top, Self::Center, Self::Bottom];

    /// Parses a case-insensitive position name.
    pub fn parse(raw: &str) -> Option<Self> {
        match raw.trim().to_ascii_lowercase().as_str() {
            "top" => Some(Self::Top),
            "center" => Some(Self::Center),
            "bottom" => Some(Self::Bottom),
            _ => None,
        }
    }

    /// Canonical lowercase JSON string representation.
    pub const fn as_str(self) -> &'static str {
        match self {
            Self::Top => "top",
            Self::Center => "center",
            Self::Bottom => "bottom",
        }
    }

    /// Fixed uniform identifier expected by `shader.wgsl`.
    pub const fn shader_id(self) -> u32 {
        match self {
            Self::Top => 0,
            Self::Center => 1,
            Self::Bottom => 2,
        }
    }
}

/// Wayland `zwlr_layer_shell_v1` stacking plane.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Hash, Default)]
pub enum LayerMode {
    Background,
    #[default]
    Bottom,
    Top,
    Overlay,
}

impl LayerMode {
    /// All supported Wayland layer-shell planes in bottom-to-top stacking order.
    pub const ALL: [Self; 4] = [Self::Background, Self::Bottom, Self::Top, Self::Overlay];

    /// Parses a case-insensitive layer plane name.
    pub fn parse(raw: &str) -> Option<Self> {
        match raw.trim().to_ascii_lowercase().as_str() {
            "background" => Some(Self::Background),
            "bottom" => Some(Self::Bottom),
            "top" => Some(Self::Top),
            "overlay" => Some(Self::Overlay),
            _ => None,
        }
    }

    /// Canonical lowercase JSON string representation.
    pub const fn as_str(self) -> &'static str {
        match self {
            Self::Background => "background",
            Self::Bottom => "bottom",
            Self::Top => "top",
            Self::Overlay => "overlay",
        }
    }

    /// Fixed numeric identifier matching bottom-to-top layer order.
    pub const fn shader_id(self) -> u32 {
        match self {
            Self::Background => 0,
            Self::Bottom => 1,
            Self::Top => 2,
            Self::Overlay => 3,
        }
    }

    /// Returns `true` when this plane stacks above normal application windows.
    pub const fn is_above_windows(self) -> bool {
        matches!(self, Self::Top | Self::Overlay)
    }
}

/// Visualizer rendering geometry and effect style.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Hash)]
pub enum Style {
    Bars,
    Segments,
    Dots,
    Wave,
    Line,
    Radial,
    Circle,
    Spectrum,
    Aurora,
    Psychedelic,
    Kaleidoscope,
    Nebula,
    Lightning,
    Perimeter,
    Monitor,
    Horizon,
    Ripples,
    Helix,
    Prism,
}

impl Style {
    /// All 19 supported visualizer styles.
    pub const ALL: [Self; 19] = [
        Self::Bars,
        Self::Segments,
        Self::Dots,
        Self::Wave,
        Self::Line,
        Self::Radial,
        Self::Circle,
        Self::Spectrum,
        Self::Aurora,
        Self::Psychedelic,
        Self::Kaleidoscope,
        Self::Nebula,
        Self::Lightning,
        Self::Perimeter,
        Self::Monitor,
        Self::Horizon,
        Self::Ripples,
        Self::Helix,
        Self::Prism,
    ];

    /// Parses a case-insensitive style name.
    pub fn parse(raw: &str) -> Option<Self> {
        match raw.trim().to_ascii_lowercase().as_str() {
            "bars" => Some(Self::Bars),
            "segments" => Some(Self::Segments),
            "dots" => Some(Self::Dots),
            "wave" => Some(Self::Wave),
            "line" => Some(Self::Line),
            "radial" => Some(Self::Radial),
            "circle" => Some(Self::Circle),
            "spectrum" => Some(Self::Spectrum),
            "aurora" => Some(Self::Aurora),
            "psychedelic" => Some(Self::Psychedelic),
            "kaleidoscope" => Some(Self::Kaleidoscope),
            "nebula" => Some(Self::Nebula),
            "lightning" => Some(Self::Lightning),
            "perimeter" => Some(Self::Perimeter),
            "monitor" => Some(Self::Monitor),
            "horizon" => Some(Self::Horizon),
            "ripples" => Some(Self::Ripples),
            "helix" => Some(Self::Helix),
            "prism" => Some(Self::Prism),
            _ => None,
        }
    }

    /// Canonical lowercase JSON string representation.
    pub const fn as_str(self) -> &'static str {
        match self {
            Self::Bars => "bars",
            Self::Segments => "segments",
            Self::Dots => "dots",
            Self::Wave => "wave",
            Self::Line => "line",
            Self::Radial => "radial",
            Self::Circle => "circle",
            Self::Spectrum => "spectrum",
            Self::Aurora => "aurora",
            Self::Psychedelic => "psychedelic",
            Self::Kaleidoscope => "kaleidoscope",
            Self::Nebula => "nebula",
            Self::Lightning => "lightning",
            Self::Perimeter => "perimeter",
            Self::Monitor => "monitor",
            Self::Horizon => "horizon",
            Self::Ripples => "ripples",
            Self::Helix => "helix",
            Self::Prism => "prism",
        }
    }

    /// Fixed uniform identifier expected by `shader.wgsl`.
    pub const fn shader_id(self) -> u32 {
        match self {
            Self::Bars => 0,
            Self::Segments => 1,
            Self::Dots => 2,
            Self::Wave => 3,
            Self::Line => 4,
            Self::Radial => 5,
            Self::Circle => 6,
            Self::Spectrum => 7,
            Self::Aurora => 8,
            Self::Psychedelic => 9,
            Self::Kaleidoscope => 10,
            Self::Nebula => 11,
            Self::Lightning => 12,
            Self::Perimeter => 13,
            Self::Monitor => 14,
            Self::Horizon => 15,
            Self::Ripples => 16,
            Self::Helix => 17,
            Self::Prism => 18,
        }
    }

    /// Returns `true` when the style spans the full monitor dimensions rather than a linear strip.
    pub const fn is_fullscreen(self) -> bool {
        matches!(
            self,
            Self::Radial
                | Self::Circle
                | Self::Psychedelic
                | Self::Kaleidoscope
                | Self::Nebula
                | Self::Perimeter
                | Self::Ripples
                | Self::Prism
        )
    }

    /// Returns `true` when the style wraps seamlessly around a closed loop (no edge fade on idle wave).
    pub const fn is_circular(self) -> bool {
        matches!(
            self,
            Self::Radial
                | Self::Circle
                | Self::Psychedelic
                | Self::Kaleidoscope
                | Self::Nebula
                | Self::Perimeter
                | Self::Prism
        )
    }
}

/// Alpha gradient direction applied from shape base to tip.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Hash)]
pub enum FadeDirection {
    FadeToBase,
    FadeToTip,
    Solid,
}

impl FadeDirection {
    /// Parses a case-insensitive fade direction string.
    pub fn parse(raw: &str) -> Option<Self> {
        match raw.trim().to_ascii_lowercase().as_str() {
            "fade_to_base" => Some(Self::FadeToBase),
            "fade_to_tip" => Some(Self::FadeToTip),
            "solid" => Some(Self::Solid),
            _ => None,
        }
    }

    /// Canonical lowercase JSON string representation.
    pub const fn as_str(self) -> &'static str {
        match self {
            Self::FadeToBase => "fade_to_base",
            Self::FadeToTip => "fade_to_tip",
            Self::Solid => "solid",
        }
    }

    /// Fixed uniform identifier expected by `shader.wgsl`.
    pub const fn shader_id(self) -> u32 {
        match self {
            Self::FadeToBase => 0,
            Self::FadeToTip => 1,
            Self::Solid => 2,
        }
    }
}

/// Output targeting policy for Wayland multi-monitor systems.
#[derive(Debug, Clone, PartialEq, Eq, Hash)]
pub enum MonitorMode {
    /// Single output: focused Hyprland monitor at reconciliation time, or first `wl_output`.
    Primary,
    /// Synchronized layer surface on every connected `wl_output`.
    All,
    /// Pinned strictly to a named Wayland output connector (e.g. `"DP-1"`).
    Named(String),
}

impl MonitorMode {
    /// Parses a monitor selector string (`"primary"`, `"all"`, or a connector name).
    pub fn parse(raw: &str) -> Self {
        let trimmed = raw.trim();
        if trimmed.is_empty() || trimmed.eq_ignore_ascii_case("primary") {
            return Self::Primary;
        }
        if trimmed.eq_ignore_ascii_case("all") {
            return Self::All;
        }
        if trimmed.bytes().any(|b| matches!(b, b'\r' | b'\n' | b'\0')) {
            return Self::Primary;
        }
        Self::Named(trimmed.to_string())
    }

    /// String representation persisted in `config.json`.
    pub fn as_str(&self) -> &str {
        match self {
            Self::Primary => "primary",
            Self::All => "all",
            Self::Named(name) => name.as_str(),
        }
    }
}

/// Complete normalized runtime configuration for Dusky Waves.
#[derive(Debug, Clone, PartialEq)]
pub struct Config {
    pub version: u32,
    pub enabled: bool,
    pub monitors: MonitorMode,
    pub layer: LayerMode,
    pub position: Position,
    pub style: Style,
    pub bars: u32,
    pub fps: u32,
    pub height_pct: f32,
    pub smoothing: f32,
    pub gain: f32,
    pub mirror: bool,
    pub shape_rounded: bool,
    pub peak_caps: bool,
    pub thickness: f32,
    pub bloom: f32,
    pub inner_glow: f32,
    pub specular_shine: f32,
    pub stardust: f32,
    pub idle_wave: bool,
    pub fade_direction: FadeDirection,
    pub fade_amount: f32,
    pub glass_blur: bool,
    pub segments_count: u32,
    pub cava_noise_reduction: f32,
    pub cava_lower_freq: u32,
    pub cava_upper_freq: u32,
    pub cava_source: String,
    pub gpu_acceleration: bool,
}

impl Default for Config {
    fn default() -> Self {
        Self {
            version: 1,
            enabled: true,
            monitors: MonitorMode::Primary,
            layer: LayerMode::Bottom,
            position: Position::Top,
            style: Style::Bars,
            bars: 72,
            fps: 60,
            height_pct: 0.50,
            smoothing: 0.50,
            gain: 1.00,
            mirror: false,
            shape_rounded: false,
            peak_caps: false,
            thickness: 0.80,
            bloom: 1.00,
            inner_glow: 0.70,
            specular_shine: 0.30,
            stardust: 0.10,
            idle_wave: true,
            fade_direction: FadeDirection::FadeToBase,
            fade_amount: 0.80,
            glass_blur: false,
            segments_count: 18,
            cava_noise_reduction: 0.77,
            cava_lower_freq: 50,
            cava_upper_freq: 10_000,
            cava_source: String::new(),
            gpu_acceleration: true,
        }
    }
}

impl Config {
    /// Parses a [`Config`] from a JSON object map, accepting whitespace-padded keys/values
    /// and coercing lenient scalar types while clamping every field to safe bounds.
    pub fn from_map(raw: &Map<String, Value>) -> Self {
        let mut cfg = Self::default();
        let defaults = Self::default();

        for (raw_key, raw_value) in raw {
            let key = raw_key.trim();
            match key {
                "version" => cfg.version = coerce_u32(raw_value, defaults.version),
                "enabled" => cfg.enabled = coerce_bool(raw_value, defaults.enabled),
                "monitors" => {
                    if let Some(s) = coerce_str_opt(raw_value) {
                        cfg.monitors = MonitorMode::parse(&s);
                    }
                }
                "layer" => {
                    if let Some(s) = coerce_str_opt(raw_value)
                        && let Some(layer) = LayerMode::parse(&s)
                    {
                        cfg.layer = layer;
                    }
                }
                "position" => {
                    if let Some(s) = coerce_str_opt(raw_value)
                        && let Some(pos) = Position::parse(&s)
                    {
                        cfg.position = pos;
                    }
                }
                "style" => {
                    if let Some(s) = coerce_str_opt(raw_value)
                        && let Some(style) = Style::parse(&s)
                    {
                        cfg.style = style;
                    }
                }
                "bars" => cfg.bars = coerce_u32(raw_value, defaults.bars),
                "fps" => cfg.fps = coerce_u32(raw_value, defaults.fps),
                "height_pct" => cfg.height_pct = coerce_f32(raw_value, defaults.height_pct),
                "smoothing" => cfg.smoothing = coerce_f32(raw_value, defaults.smoothing),
                "gain" => cfg.gain = coerce_f32(raw_value, defaults.gain),
                "mirror" => cfg.mirror = coerce_bool(raw_value, defaults.mirror),
                "shape_rounded" => {
                    cfg.shape_rounded = coerce_bool(raw_value, defaults.shape_rounded)
                }
                "peak_caps" => cfg.peak_caps = coerce_bool(raw_value, defaults.peak_caps),
                "thickness" => cfg.thickness = coerce_f32(raw_value, defaults.thickness),
                "bloom" => cfg.bloom = coerce_f32(raw_value, defaults.bloom),
                "inner_glow" => cfg.inner_glow = coerce_f32(raw_value, defaults.inner_glow),
                "specular_shine" => {
                    cfg.specular_shine = coerce_f32(raw_value, defaults.specular_shine)
                }
                "stardust" => cfg.stardust = coerce_f32(raw_value, defaults.stardust),
                "idle_wave" => cfg.idle_wave = coerce_bool(raw_value, defaults.idle_wave),
                "fade_direction" => {
                    if let Some(s) = coerce_str_opt(raw_value)
                        && let Some(fade) = FadeDirection::parse(&s)
                    {
                        cfg.fade_direction = fade;
                    }
                }
                "fade_amount" => cfg.fade_amount = coerce_f32(raw_value, defaults.fade_amount),
                "glass_blur" => cfg.glass_blur = coerce_bool(raw_value, defaults.glass_blur),
                "segments_count" => {
                    cfg.segments_count = coerce_u32(raw_value, defaults.segments_count)
                }
                "cava_noise_reduction" => {
                    cfg.cava_noise_reduction = coerce_f32(raw_value, defaults.cava_noise_reduction)
                }
                "cava_lower_freq" => {
                    cfg.cava_lower_freq = coerce_u32(raw_value, defaults.cava_lower_freq)
                }
                "cava_upper_freq" => {
                    cfg.cava_upper_freq = coerce_u32(raw_value, defaults.cava_upper_freq)
                }
                "cava_source" => {
                    cfg.cava_source = coerce_str_opt(raw_value).unwrap_or_default();
                }
                "gpu_acceleration" => {
                    cfg.gpu_acceleration = coerce_bool(raw_value, defaults.gpu_acceleration)
                }
                _ => {}
            }
        }

        cfg.normalize();
        cfg
    }

    /// Clamps every field to valid runtime bounds and enforces invariants
    /// (even bar count for stereo Cava, ordered frequency cutoffs, INI-safe source).
    pub fn normalize(&mut self) {
        let d = Self::default();
        self.version = self.version.clamp(1, 1000);

        self.bars = self.bars.clamp(16, MAX_BARS as u32);
        if !self.bars.is_multiple_of(2) {
            self.bars = self.bars.saturating_sub(1).max(16);
        }

        self.fps = self.fps.clamp(1, 240);
        self.height_pct = clamp_finite(self.height_pct, 0.05, 1.0, d.height_pct);
        self.smoothing = clamp_finite(self.smoothing, 0.0, 0.99, d.smoothing);
        self.gain = clamp_finite(self.gain, 0.0, 10.0, d.gain);
        self.thickness = clamp_finite(self.thickness, 0.05, 1.0, d.thickness);
        self.bloom = clamp_finite(self.bloom, 0.0, 1.0, d.bloom);
        self.inner_glow = clamp_finite(self.inner_glow, 0.0, 1.0, d.inner_glow);
        self.specular_shine = clamp_finite(self.specular_shine, 0.0, 1.0, d.specular_shine);
        self.stardust = clamp_finite(self.stardust, 0.0, 1.0, d.stardust);
        self.fade_amount = clamp_finite(self.fade_amount, 0.0, 1.0, d.fade_amount);
        self.segments_count = self.segments_count.clamp(1, 128);

        self.cava_noise_reduction =
            clamp_finite(self.cava_noise_reduction, 0.0, 1.0, d.cava_noise_reduction);
        self.cava_lower_freq = self.cava_lower_freq.clamp(20, 19_999);
        let min_upper = self.cava_lower_freq.saturating_add(1);
        self.cava_upper_freq = self.cava_upper_freq.clamp(min_upper, 20_000);

        self.cava_source = self.cava_source.trim().to_string();
        if self
            .cava_source
            .bytes()
            .any(|b| matches!(b, b'\r' | b'\n' | b'\0'))
        {
            self.cava_source.clear();
        }
    }

    /// Serializes canonical configuration fields into a deterministic JSON object map.
    pub fn to_map(&self) -> Map<String, Value> {
        let mut map = Map::with_capacity(KNOWN_KEYS.len());
        map.insert("version".into(), Value::from(self.version));
        map.insert("enabled".into(), Value::from(self.enabled));
        map.insert("monitors".into(), Value::from(self.monitors.as_str()));
        map.insert("layer".into(), Value::from(self.layer.as_str()));
        map.insert("position".into(), Value::from(self.position.as_str()));
        map.insert("style".into(), Value::from(self.style.as_str()));
        map.insert("bars".into(), Value::from(self.bars));
        map.insert("fps".into(), Value::from(self.fps));
        map.insert("height_pct".into(), json_f32(self.height_pct));
        map.insert("smoothing".into(), json_f32(self.smoothing));
        map.insert("gain".into(), json_f32(self.gain));
        map.insert("mirror".into(), Value::from(self.mirror));
        map.insert("shape_rounded".into(), Value::from(self.shape_rounded));
        map.insert("peak_caps".into(), Value::from(self.peak_caps));
        map.insert("thickness".into(), json_f32(self.thickness));
        map.insert("bloom".into(), json_f32(self.bloom));
        map.insert("inner_glow".into(), json_f32(self.inner_glow));
        map.insert("specular_shine".into(), json_f32(self.specular_shine));
        map.insert("stardust".into(), json_f32(self.stardust));
        map.insert("idle_wave".into(), Value::from(self.idle_wave));
        map.insert(
            "fade_direction".into(),
            Value::from(self.fade_direction.as_str()),
        );
        map.insert("fade_amount".into(), json_f32(self.fade_amount));
        map.insert("glass_blur".into(), Value::from(self.glass_blur));
        map.insert("segments_count".into(), Value::from(self.segments_count));
        map.insert(
            "cava_noise_reduction".into(),
            json_f32(self.cava_noise_reduction),
        );
        map.insert("cava_lower_freq".into(), Value::from(self.cava_lower_freq));
        map.insert("cava_upper_freq".into(), Value::from(self.cava_upper_freq));
        map.insert("cava_source".into(), Value::from(self.cava_source.as_str()));
        map.insert(
            "gpu_acceleration".into(),
            Value::from(self.gpu_acceleration),
        );
        map
    }

    /// Returns `true` if any Cava subprocess setting changed between `self` and `other`.
    pub fn cava_settings_differ(&self, other: &Self) -> bool {
        self.bars != other.bars
            || self.fps != other.fps
            || self.cava_lower_freq != other.cava_lower_freq
            || self.cava_upper_freq != other.cava_upper_freq
            || (self.cava_noise_reduction - other.cava_noise_reduction).abs() > 1e-6
            || self.cava_source != other.cava_source
    }

    /// Returns `true` if layer surface geometry, stacking plane, anchoring, margins, or output selection changed.
    pub fn surface_layout_differs(&self, other: &Self) -> bool {
        if self.monitors != other.monitors
            || self.layer != other.layer
            || self.position != other.position
            || self.style.is_fullscreen() != other.style.is_fullscreen()
            || (self.height_pct - other.height_pct).abs() > 1e-6
        {
            return true;
        }
        if self.style.is_fullscreen() {
            return false;
        }
        self.style != other.style
            || (self.bloom - other.bloom).abs() > 1e-6
            || (self.style == Style::Dots && self.bars != other.bars)
            || (matches!(self.style, Style::Line | Style::Spectrum | Style::Helix)
                && (self.thickness - other.thickness).abs() > 1e-6)
    }

    /// Computes the extra vertical margin (in logical pixels) needed on one outer edge
    /// so bloom halos, dot radii, plasma ribbons, helix strands, and lightning arcs never clip.
    fn single_edge_margin_px(&self, monitor_w: u32) -> u32 {
        let bloom = self.bloom.clamp(0.0, 1.0);
        let thickness = self.thickness.clamp(0.05, 1.0);
        let raw = match self.style {
            Style::Bars => 24.0 * bloom + 8.0,
            Style::Segments => 6.0 * bloom + 4.0,
            Style::Dots => {
                let dot_radius = (monitor_w.max(1) as f32) / (self.bars.max(1) as f32) * 0.5;
                dot_radius + 16.0 * bloom + 4.0
            }
            Style::Wave => 30.0 * bloom + 4.0,
            Style::Line => (thickness * 5.0 + 1.0) + 18.0 * bloom + 4.0,
            Style::Spectrum => (3.0 + thickness * 2.5) * 5.0 + 4.0,
            Style::Aurora => 108.0,
            Style::Lightning => 132.0,
            Style::Monitor => (10.0 + 18.0 * bloom) * 3.0 + 6.0,
            Style::Horizon => 24.0 * bloom + 8.0,
            Style::Helix => (thickness * 4.5 + 2.0) + 24.0 * bloom + 8.0,
            _ => 0.0,
        };
        raw.ceil() as u32
    }

    /// Computes logical `(surface_height, content_height, top_margin)` for a monitor height.
    pub fn surface_vertical_geometry(&self, monitor_w: u32, monitor_h: u32) -> (u32, f32, i32) {
        let mon_h = monitor_h.max(1);
        let mon_w = monitor_w.max(1);
        let content_h = ((mon_h as f32) * self.height_pct).floor().max(1.0);

        if self.style.is_fullscreen() {
            return (mon_h, content_h, 0);
        }

        let edge_margin = self.single_edge_margin_px(mon_w);
        // Center-anchored linear styles radiate symmetrically both upward and downward.
        let total_margin = match self.position {
            Position::Center => edge_margin.saturating_mul(2),
            Position::Top | Position::Bottom => edge_margin,
        };
        let win_h = (content_h as u32).saturating_add(total_margin).min(mon_h).max(1);

        let top_margin = match self.position {
            Position::Top | Position::Bottom => 0,
            Position::Center => ((mon_h.saturating_sub(win_h)) / 2) as i32,
        };
        (win_h, content_h, top_margin)
    }
}

/// Distinguishes a missing JSON file from an unreadable or malformed one.
#[derive(Debug, Clone, PartialEq, Eq)]
pub enum LoadJsonError {
    NotFound,
    Invalid(String),
}

/// Result of `--setup` / first-boot configuration deployment or normalization.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum DeployOutcome {
    CreatedDefaults,
    MergedExisting,
    ResetDefaults,
}

/// Resolves `$XDG_CONFIG_HOME` with fallback to `$HOME/.config`.
pub fn xdg_config_dir() -> PathBuf {
    if let Some(dir) = env::var_os("XDG_CONFIG_HOME")
        .filter(|v| !v.is_empty())
        .map(PathBuf::from)
        .filter(|p| p.is_absolute())
    {
        return dir;
    }
    home_dir().join(".config")
}

/// Resolves `$XDG_CACHE_HOME` with fallback to `$HOME/.cache`.
pub fn xdg_cache_dir() -> PathBuf {
    if let Some(dir) = env::var_os("XDG_CACHE_HOME")
        .filter(|v| !v.is_empty())
        .map(PathBuf::from)
        .filter(|p| p.is_absolute())
    {
        return dir;
    }
    home_dir().join(".cache")
}

/// Resolves `$XDG_RUNTIME_DIR`, creating a per-UID `/tmp` fallback only when unset.
pub fn runtime_dir() -> PathBuf {
    if let Some(dir) = env::var_os("XDG_RUNTIME_DIR")
        .filter(|v| !v.is_empty())
        .map(PathBuf::from)
        .filter(|p| p.is_absolute() && p.is_dir())
    {
        return dir;
    }
    let uid = unsafe { libc::geteuid() };
    let fallback = PathBuf::from(format!("/tmp/dusky-runtime-{uid}"));
    if !fallback.exists() {
        let _ = fs::create_dir_all(&fallback);
        let _ = fs::set_permissions(&fallback, fs::Permissions::from_mode(0o700));
    }
    fallback
}

/// Returns the user's home directory from `$HOME`, falling back to `/tmp` if unset.
pub fn home_dir() -> PathBuf {
    env::var_os("HOME")
        .filter(|v| !v.is_empty())
        .map(PathBuf::from)
        .unwrap_or_else(|| PathBuf::from("/tmp"))
}

/// Canonical Dusky Waves configuration directory (`~/.config/dusky/waves`).
pub fn config_dir() -> PathBuf {
    xdg_config_dir().join("dusky").join("waves")
}

/// Canonical Dusky Waves configuration file (`~/.config/dusky/waves/config.json`).
pub fn config_file() -> PathBuf {
    config_dir().join("config.json")
}

/// Cache path for the generated Cava 1.0.0 configuration file.
pub fn cava_config_file() -> PathBuf {
    xdg_cache_dir().join("dusky").join("cava_waves.conf")
}

/// Single-instance daemon lock file path (inode retained across restarts).
pub fn instance_lock_path() -> PathBuf {
    runtime_dir().join(format!("{APP_NAME}.lock"))
}

/// Client startup serialization lock path for `toggle`/`overlay`/`enable`.
pub fn client_lock_path() -> PathBuf {
    runtime_dir().join(format!("{APP_NAME}-client.lock"))
}

/// Unix domain control socket path.
pub fn control_socket_path() -> PathBuf {
    runtime_dir().join(format!("{APP_NAME}.sock"))
}

/// Merges normalized [`Config`] settings onto an existing JSON object while preserving
/// unknown extension keys verbatim and removing whitespace-padded duplicates of known keys.
pub fn merge_config_document(existing: &Map<String, Value>, config: &Config) -> Map<String, Value> {
    let mut merged = Map::new();
    for (key, value) in existing {
        if !KNOWN_KEYS.contains(&key.trim()) {
            merged.insert(key.clone(), value.clone());
        }
    }
    for (key, value) in config.to_map() {
        merged.insert(key, value);
    }
    merged
}

/// Reads and parses a JSON object from `path`, distinguishing missing files from errors.
pub fn load_json_object(path: &Path) -> Result<Map<String, Value>, LoadJsonError> {
    let text = match fs::read_to_string(path) {
        Ok(content) => content,
        Err(err) if err.kind() == std::io::ErrorKind::NotFound => {
            return Err(LoadJsonError::NotFound);
        }
        Err(err) => {
            return Err(LoadJsonError::Invalid(format!(
                "Failed reading {}: {err}",
                path.display()
            )));
        }
    };

    let parsed: Value = serde_json::from_str(&text).map_err(|err| {
        LoadJsonError::Invalid(format!("Invalid JSON in {}: {err}", path.display()))
    })?;

    match parsed {
        Value::Object(map) => Ok(map),
        _ => Err(LoadJsonError::Invalid(format!(
            "JSON file {} is not an object",
            path.display()
        ))),
    }
}

/// Atomically writes UTF-8 text to `path` via a sibling temp file, `fsync`, and `rename`.
pub fn atomic_write_text(path: &Path, text: &str) -> Result<(), String> {
    let parent = path
        .parent()
        .ok_or_else(|| format!("Invalid path with no parent: {}", path.display()))?;
    fs::create_dir_all(parent)
        .map_err(|err| format!("Failed creating {}: {err}", parent.display()))?;

    let name = path
        .file_name()
        .and_then(|s| s.to_str())
        .unwrap_or("config");
    let seq = ATOMIC_WRITE_SEQ.fetch_add(1, Ordering::Relaxed);
    let tmp = parent.join(format!(".{name}.{}.{seq}.tmp", std::process::id()));

    let write_res = (|| -> std::io::Result<()> {
        let mut file = File::create(&tmp)?;
        file.write_all(text.as_bytes())?;
        file.flush()?;
        file.sync_all()?;
        fs::rename(&tmp, path)?;
        Ok(())
    })();

    if let Err(err) = write_res {
        let _ = fs::remove_file(&tmp);
        return Err(format!("Failed writing {}: {err}", path.display()));
    }
    Ok(())
}

/// Atomically serializes a pretty-printed JSON object with trailing newline.
pub fn atomic_write_json(path: &Path, object: &Map<String, Value>) -> Result<(), String> {
    let mut text = serde_json::to_string_pretty(&Value::Object(object.clone()))
        .map_err(|err| format!("Failed serializing JSON for {}: {err}", path.display()))?;
    text.push('\n');
    atomic_write_text(path, &text)
}

/// Saves `config` atomically to `path`, preserving unknown keys and refusing to
/// clobber an existing malformed or unreadable configuration file.
pub fn save_config_to(path: &Path, config: &Config) -> Result<(), String> {
    let existing = match load_json_object(path) {
        Ok(map) => map,
        Err(LoadJsonError::NotFound) => Map::new(),
        Err(LoadJsonError::Invalid(reason)) => {
            return Err(format!(
                "Refusing to overwrite unreadable configuration ({reason})"
            ));
        }
    };
    let merged = merge_config_document(&existing, config);
    atomic_write_json(path, &merged)
}

/// Deploys, normalizes, or resets `target`:
/// - `force == true`: overwrites `target` with factory defaults.
/// - Existing valid `target`: merges & normalizes while preserving unknown extension keys.
/// - Existing malformed `target`: refuses overwrite and returns `Err`.
/// - Missing `target`: writes clean factory defaults to `target`.
pub fn deploy_config(target: &Path, force: bool) -> Result<(Config, DeployOutcome), String> {
    if force {
        let cfg = Config::default();
        atomic_write_json(target, &cfg.to_map())?;
        return Ok((cfg, DeployOutcome::ResetDefaults));
    }

    match load_json_object(target) {
        Ok(existing) => {
            let cfg = Config::from_map(&existing);
            let merged = merge_config_document(&existing, &cfg);
            atomic_write_json(target, &merged)?;
            Ok((cfg, DeployOutcome::MergedExisting))
        }
        Err(LoadJsonError::Invalid(reason)) => Err(format!(
            "Refusing to overwrite invalid configuration: {reason}"
        )),
        Err(LoadJsonError::NotFound) => {
            let cfg = Config::default();
            atomic_write_json(target, &cfg.to_map())?;
            Ok((cfg, DeployOutcome::CreatedDefaults))
        }
    }
}

/// Loads initial daemon configuration, creating defaults if absent while falling back
/// to in-memory defaults without overwriting if `target` is malformed.
pub fn load_or_bootstrap_config(target: &Path) -> Config {
    match load_json_object(target) {
        Ok(map) => Config::from_map(&map),
        Err(LoadJsonError::Invalid(reason)) => {
            eprintln!("Error: {reason}; starting with default settings without overwriting file.");
            Config::default()
        }
        Err(LoadJsonError::NotFound) => match deploy_config(target, false) {
            Ok((cfg, _)) => cfg,
            Err(err) => {
                eprintln!("Warning: could not write initial config ({err}); using defaults.");
                Config::default()
            }
        },
    }
}

fn clamp_finite(value: f32, lo: f32, hi: f32, default: f32) -> f32 {
    if value.is_finite() {
        value.clamp(lo, hi)
    } else {
        default
    }
}

/// Rounds float values cleanly to 4 decimal places so `0.80_f32` serializes as `0.8` rather than `0.800000011920929`.
fn json_f32(value: f32) -> Value {
    let rounded = ((value as f64) * 10_000.0).round() / 10_000.0;
    Number::from_f64(rounded)
        .map(Value::Number)
        .unwrap_or_else(|| Value::from(0.0))
}

fn coerce_bool(value: &Value, default: bool) -> bool {
    match value {
        Value::Bool(b) => *b,
        Value::Number(n) => {
            if let Some(i) = n.as_i64() {
                i != 0
            } else if let Some(u) = n.as_u64() {
                u != 0
            } else if let Some(f) = n.as_f64() {
                if f.is_finite() { f != 0.0 } else { default }
            } else {
                default
            }
        }
        Value::String(s) => match s.trim().to_ascii_lowercase().as_str() {
            "1" | "true" | "yes" | "on" => true,
            "0" | "false" | "no" | "off" => false,
            _ => default,
        },
        _ => default,
    }
}

fn coerce_u32(value: &Value, default: u32) -> u32 {
    match value {
        Value::Number(n) => {
            if let Some(u) = n.as_u64() {
                u.min(u32::MAX as u64) as u32
            } else if let Some(i) = n.as_i64() {
                if i <= 0 {
                    0
                } else {
                    i.min(u32::MAX as i64) as u32
                }
            } else if let Some(f) = n.as_f64() {
                if f.is_finite() {
                    f.clamp(0.0, u32::MAX as f64) as u32
                } else {
                    default
                }
            } else {
                default
            }
        }
        Value::String(s) => match s.trim().parse::<f64>() {
            Ok(f) if f.is_finite() => f.clamp(0.0, u32::MAX as f64) as u32,
            _ => default,
        },
        _ => default,
    }
}

fn coerce_f32(value: &Value, default: f32) -> f32 {
    match value {
        Value::Number(n) => n
            .as_f64()
            .filter(|f| f.is_finite())
            .map(|f| f as f32)
            .unwrap_or(default),
        Value::String(s) => s
            .trim()
            .parse::<f64>()
            .ok()
            .filter(|f| f.is_finite())
            .map(|f| f as f32)
            .unwrap_or(default),
        _ => default,
    }
}

fn coerce_str_opt(value: &Value) -> Option<String> {
    match value {
        Value::String(s) => Some(s.trim().to_string()),
        Value::Number(n) => Some(n.to_string()),
        Value::Bool(b) => Some(b.to_string()),
        _ => None,
    }
}

#[cfg(test)]
#[allow(clippy::field_reassign_with_default)]
mod tests {
    use super::*;
    use std::sync::atomic::AtomicUsize;

    static TEST_DIR_SEQ: AtomicUsize = AtomicUsize::new(0);

    fn temp_dir(label: &str) -> PathBuf {
        let id = TEST_DIR_SEQ.fetch_add(1, Ordering::Relaxed);
        let dir = env::temp_dir().join(format!(
            "dusky-waves-cfg-{label}-{}-{id}",
            std::process::id()
        ));
        let _ = fs::remove_dir_all(&dir);
        fs::create_dir_all(&dir).unwrap();
        dir
    }

    #[test]
    fn config_bounds_coercion_and_round_trip() {
        let raw: Value = serde_json::json!({
            "bars": 17,
            "inner_glow": 9,
            "specular_shine": -1,
            "stardust": 5,
            "fps": "nan",
            "cava_lower_freq": 99999,
            "cava_upper_freq": 5,
            "cava_source": "bad\n[output]",
            "height_pct": "inf",
            " style ": " nebula ",
            "monitors": " DP-1 ",
            "peak_caps": "yes",
        });
        let cfg = Config::from_map(raw.as_object().unwrap());
        assert_eq!(cfg.bars, 16);
        assert_eq!(cfg.inner_glow, 1.0);
        assert_eq!(cfg.specular_shine, 0.0);
        assert_eq!(cfg.stardust, 1.0);
        assert_eq!(cfg.fps, 60);
        assert!(cfg.cava_lower_freq < cfg.cava_upper_freq);
        assert_eq!(cfg.cava_source, "");
        assert_eq!(cfg.height_pct, 0.50);
        assert_eq!(cfg.style, Style::Nebula);
        assert_eq!(cfg.monitors, MonitorMode::Named("DP-1".into()));
        assert!(cfg.peak_caps);
        assert_eq!(cfg, Config::from_map(&cfg.to_map()));
    }

    #[test]
    fn save_preserves_extensions_dedupes_aliases_and_refuses_malformed() {
        let dir = temp_dir("save");
        let path = dir.join("config.json");

        let initial = serde_json::json!({
            "enabled": true,
            " enabled ": false,
            " extension ": {"text": " keep whitespace ", "nested": [1, 2]}
        });
        fs::write(&path, serde_json::to_string(&initial).unwrap()).unwrap();

        let mut cfg = Config::from_map(&load_json_object(&path).unwrap());
        cfg.enabled = true;
        save_config_to(&path, &cfg).unwrap();

        let saved = load_json_object(&path).unwrap();
        assert_eq!(saved.get("enabled"), Some(&Value::Bool(true)));
        assert!(!saved.contains_key(" enabled "));
        assert_eq!(
            saved.get(" extension "),
            initial.as_object().unwrap().get(" extension ")
        );

        fs::write(&path, "broken-json").unwrap();
        assert!(save_config_to(&path, &cfg).is_err());
        assert_eq!(fs::read_to_string(&path).unwrap(), "broken-json");

        let _ = fs::remove_dir_all(&dir);
    }

    #[test]
    fn deploy_creates_normalizes_resets_and_protects_malformed() {
        let dir = temp_dir("deploy");
        let target = dir.join("waves/config.json");

        let (created_cfg, created_outcome) = deploy_config(&target, false).unwrap();
        assert_eq!(created_outcome, DeployOutcome::CreatedDefaults);
        assert_eq!(created_cfg, Config::default());
        assert!(!created_cfg.glass_blur);

        fs::write(
            &target,
            r#"{"style":"circle","bars":97,"gain":2.5,"extension":"preserve-me"}"#,
        )
        .unwrap();
        let (merged_cfg, merged_outcome) = deploy_config(&target, false).unwrap();
        assert_eq!(merged_outcome, DeployOutcome::MergedExisting);
        assert_eq!(merged_cfg.style, Style::Circle);
        assert_eq!(merged_cfg.bars, 96);
        assert_eq!(merged_cfg.gain, 2.5);
        let saved = load_json_object(&target).unwrap();
        assert_eq!(saved.get("extension"), Some(&Value::from("preserve-me")));

        // Existing malformed target must never be clobbered without --reset.
        fs::write(&target, "{malformed").unwrap();
        assert!(deploy_config(&target, false).is_err());
        assert_eq!(fs::read_to_string(&target).unwrap(), "{malformed");

        // --reset restores factory defaults cleanly.
        let (reset_cfg, reset_outcome) = deploy_config(&target, true).unwrap();
        assert_eq!(reset_outcome, DeployOutcome::ResetDefaults);
        assert_eq!(reset_cfg, Config::default());

        let _ = fs::remove_dir_all(&dir);
    }

    #[test]
    fn every_style_has_unique_shader_id_and_round_trips() {
        let mut seen = [false; 19];
        for style in Style::ALL {
            let id = style.shader_id() as usize;
            assert!(id < seen.len());
            assert!(!seen[id], "duplicate shader_id {id}");
            seen[id] = true;
            assert_eq!(Style::parse(style.as_str()), Some(style));
        }
        assert!(Style::Perimeter.is_fullscreen());
        assert!(Style::Perimeter.is_circular());
        assert!(Style::Ripples.is_fullscreen());
        assert!(!Style::Ripples.is_circular());
        assert!(!Style::Helix.is_fullscreen());
        assert!(!Style::Helix.is_circular());
        assert!(Style::Prism.is_fullscreen());
        assert!(Style::Prism.is_circular());
    }

    #[test]
    fn layer_mode_round_trips_and_triggers_surface_layout_diff() {
        let mut seen = [false; 4];
        for layer in LayerMode::ALL {
            let id = layer.shader_id() as usize;
            assert!(id < seen.len());
            assert!(!seen[id], "duplicate layer shader_id {id}");
            seen[id] = true;
            assert_eq!(LayerMode::parse(layer.as_str()), Some(layer));
        }
        assert!(!LayerMode::Background.is_above_windows());
        assert!(!LayerMode::Bottom.is_above_windows());
        assert!(LayerMode::Top.is_above_windows());
        assert!(LayerMode::Overlay.is_above_windows());

        let raw: Value = serde_json::json!({ " layer ": " OVERLAY " });
        let parsed = Config::from_map(raw.as_object().unwrap());
        assert_eq!(parsed.layer, LayerMode::Overlay);
        assert_eq!(parsed, Config::from_map(&parsed.to_map()));

        // Layer change must trigger reconciliation even on fullscreen styles.
        let mut a = Config::default();
        a.style = Style::Perimeter;
        a.layer = LayerMode::Bottom;
        let mut b = a.clone();
        b.layer = LayerMode::Overlay;
        assert!(a.surface_layout_differs(&b));

        // Helix thickness change triggers layout reconciliation and allocates positive margin.
        let mut h1 = Config::default();
        h1.style = Style::Helix;
        h1.thickness = 0.4;
        let mut h2 = h1.clone();
        h2.thickness = 0.9;
        assert!(h1.surface_layout_differs(&h2));
        let (hh1, content_h, _) = h1.surface_vertical_geometry(1920, 1080);
        let (hh2, _, _) = h2.surface_vertical_geometry(1920, 1080);
        assert!(hh1 > content_h as u32);
        assert!(hh2 >= hh1);
    }

    #[test]
    fn linear_surface_geometry_scales_with_style_bloom_and_center_doubling() {
        let mut cfg = Config::default();
        cfg.style = Style::Bars;
        cfg.bloom = 1.0;
        cfg.height_pct = 0.5;
        cfg.bars = 72;

        cfg.position = Position::Top;
        let (h_top, content_h, top_margin_top) = cfg.surface_vertical_geometry(1920, 1080);
        assert_eq!(content_h, 540.0);
        assert_eq!(h_top, 540 + 32);
        assert_eq!(top_margin_top, 0);

        cfg.position = Position::Center;
        let (h_ctr, _, top_margin_ctr) = cfg.surface_vertical_geometry(1920, 1080);
        // Center doubles the single-edge margin (32 * 2 = 64).
        assert_eq!(h_ctr, 540 + 64);
        assert_eq!(top_margin_ctr, (1080 - h_ctr) as i32 / 2);

        // Lightning and Aurora allocate wider margins than Bars.
        let mut cfg_lightning = cfg.clone();
        cfg_lightning.style = Style::Lightning;
        assert!(cfg.surface_layout_differs(&cfg_lightning));
        let (h_light, _, _) = cfg_lightning.surface_vertical_geometry(1920, 1080);
        assert!(h_light > h_ctr);

        // Changing bloom on a linear style triggers layout reconciliation.
        let mut cfg_no_bloom = cfg.clone();
        cfg_no_bloom.bloom = 0.0;
        assert!(cfg.surface_layout_differs(&cfg_no_bloom));

        cfg.style = Style::Perimeter;
        let (fh, fcontent, fmargin) = cfg.surface_vertical_geometry(1920, 1080);
        assert_eq!((fh, fcontent, fmargin), (1080, 540.0, 0));
    }
}
