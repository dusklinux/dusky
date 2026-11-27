//! Dynamic Matugen theme loader for Dusky Clock.
//!
//! Reads `~/.config/matugen/generated/dusky.json` (with graceful fallbacks) using
//! stat-gated `ThemeStamp` checks so idle ticks cost a single `stat()` syscall
//! and wallpaper changes re-harmonize the entire UI.

use crate::model::world::DayPhase;
use iced_core::Color;
use std::os::unix::fs::MetadataExt;
use std::path::{Path, PathBuf};
use std::time::SystemTime;
use std::{env, fs};

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct ThemeStamp {
    path: PathBuf,
    ino: u64,
    modified: Option<SystemTime>,
    len: u64,
}

impl ThemeStamp {
    fn read(path: &Path) -> Option<Self> {
        let meta = fs::metadata(path).ok()?;
        Some(Self {
            path: path.to_path_buf(),
            ino: meta.ino(),
            modified: meta.modified().ok(),
            len: meta.len(),
        })
    }
}

#[derive(Debug, Clone, Copy, PartialEq)]
pub struct AppTheme {
    pub bg: Color,
    pub sidebar_bg: Color,
    pub surface: Color,
    pub card_bg: Color,
    pub card_hover: Color,
    pub border: Color,
    pub fg: Color,
    pub fg_muted: Color,
    pub accent: Color,
    pub accent_hover: Color,
    pub accent_fg: Color,
    pub secondary: Color,
    pub tertiary: Color,
    pub profiles: [Color; 3],
    pub danger: Color,
    pub danger_bg: Color,
    pub danger_fg: Color,
}

impl Default for AppTheme {
    fn default() -> Self {
        Self {
            bg: Color::from_rgb8(13, 14, 18),              // #0d0e12
            sidebar_bg: Color::from_rgb8(13, 14, 18),      // #0d0e12
            surface: Color::from_rgb8(13, 14, 18),         // #0d0e12
            card_bg: Color::from_rgb8(18, 19, 24),         // #121318
            card_hover: Color::from_rgb8(22, 24, 30),      // #16181e
            border: Color::from_rgb8(67, 71, 80),          // #434750
            fg: Color::from_rgb8(226, 226, 232),           // #e2e2e8
            fg_muted: Color::from_rgb8(196, 198, 210),     // #c4c6d2
            accent: Color::from_rgb8(175, 198, 255),       // #afc6ff
            accent_hover: Color::from_rgb8(216, 226, 255), // #d8e2ff
            accent_fg: Color::from_rgb8(0, 45, 108),       // #002d6c
            secondary: Color::from_rgb8(186, 198, 231),    // #bac6e7
            tertiary: Color::from_rgb8(255, 184, 104),     // #ffb868
            profiles: [
                Color::from_rgb8(158, 228, 169), // #9ee4a9 (mint / success)
                Color::from_rgb8(138, 180, 250), // #8ab4fa (sky)
                Color::from_rgb8(240, 140, 179), // #f08cb3 (rose)
            ],
            danger: Color::from_rgb8(255, 180, 171), // #ffb4ab
            danger_bg: Color::from_rgb8(147, 0, 10), // #93000a
            danger_fg: Color::from_rgb8(255, 218, 214),
        }
    }
}

pub fn hex_to_color(hex: &str) -> Option<Color> {
    let hex = hex.trim().trim_start_matches('#');
    if hex.len() != 6 || !hex.is_ascii() {
        return None;
    }
    Some(Color::from_rgb8(
        u8::from_str_radix(&hex[0..2], 16).ok()?,
        u8::from_str_radix(&hex[2..4], 16).ok()?,
        u8::from_str_radix(&hex[4..6], 16).ok()?,
    ))
}

pub fn color_to_hex(color: Color) -> String {
    let r = (color.r.clamp(0.0, 1.0) * 255.0).round() as u8;
    let g = (color.g.clamp(0.0, 1.0) * 255.0).round() as u8;
    let b = (color.b.clamp(0.0, 1.0) * 255.0).round() as u8;
    format!("#{r:02x}{g:02x}{b:02x}")
}

/// Relative sRGB luminance (0.0 = black, 1.0 = white).
pub fn relative_luminance(color: Color) -> f32 {
    fn channel(c: f32) -> f32 {
        if c <= 0.03928 {
            c / 12.92
        } else {
            ((c + 0.055) / 1.055).powf(2.4)
        }
    }
    0.2126 * channel(color.r) + 0.7152 * channel(color.g) + 0.0722 * channel(color.b)
}

/// Pick a crisp high-contrast foreground color for arbitrary pill or button fills.
pub fn contrasting_fg(bg: Color) -> Color {
    if relative_luminance(bg) > 0.36 {
        Color::from_rgb8(14, 16, 22)
    } else {
        Color::from_rgb8(244, 246, 250)
    }
}

/// Opaque sRGB mix: prevents washed-out GPU alpha blending on dark/light wgpu surfaces.
pub fn mix(base: Color, tint: Color, amount: f32) -> Color {
    let t = amount.clamp(0.0, 1.0);
    Color::from_rgb(
        base.r + (tint.r - base.r) * t,
        base.g + (tint.g - base.g) * t,
        base.b + (tint.b - base.b) * t,
    )
}

/// Scale HSV saturation without changing hue, value, or alpha.
pub fn saturate(color: Color, factor: f32) -> Color {
    let max = color.r.max(color.g).max(color.b);
    let min = color.r.min(color.g).min(color.b);
    let chroma = max - min;
    if chroma <= f32::EPSILON {
        return color;
    }
    let factor = factor.min(max / chroma);
    Color {
        r: max - (max - color.r) * factor,
        g: max - (max - color.g) * factor,
        b: max - (max - color.b) * factor,
        a: color.a,
    }
}

impl AppTheme {
    pub fn palette_path() -> PathBuf {
        let base = env::var_os("XDG_CONFIG_HOME")
            .filter(|p| !p.is_empty())
            .map(PathBuf::from)
            .filter(|p| p.is_absolute())
            .unwrap_or_else(|| {
                PathBuf::from(env::var_os("HOME").unwrap_or_default()).join(".config")
            });

        for candidate in [
            "matugen/generated/dusky.json",
            "matugen/generated/dusky_rust.json",
            "matugen/generated/dusky_clock.json",
            "matugen/generated/dusky_center.json",
            "matugen/generated/dusky_tray.json",
        ] {
            let path = base.join(candidate);
            if path.is_file() {
                return path;
            }
        }

        base.join("matugen/generated/dusky.json")
    }

    pub fn load_with_stamp() -> (Self, Option<ThemeStamp>) {
        match Self::load_if_changed(None) {
            Some((theme, stamp)) => (theme, Some(stamp)),
            None => (Self::default(), None),
        }
    }

    /// Re-read and parse the active palette only if its path, inode, mtime, or size changed.
    pub fn load_if_changed(last: Option<&ThemeStamp>) -> Option<(Self, ThemeStamp)> {
        let path = Self::palette_path();
        Self::load_path_if_changed(&path, last)
    }

    fn load_path_if_changed(path: &Path, last: Option<&ThemeStamp>) -> Option<(Self, ThemeStamp)> {
        let stamp = ThemeStamp::read(path)?;
        if last == Some(&stamp) {
            return None;
        }
        let raw = fs::read_to_string(path).ok()?;
        let theme = Self::parse(&raw)?;
        Some((theme, stamp))
    }

    fn parse(raw: &str) -> Option<Self> {
        let json: serde_json::Value = serde_json::from_str(raw).ok()?;
        let color = |key: &str| hex_to_color(json.get(key)?.as_str()?);
        let defaults = Self::default();

        let bg = color("bg")?;
        let fg = color("fg")?;
        let accent = color("accent").or_else(|| color("primary"))?;
        let accent_hover = color("accent_hover").unwrap_or_else(|| mix(accent, fg, 0.22));
        let accent_fg = color("accent_fg").unwrap_or_else(|| contrasting_fg(accent));
        let secondary = color("secondary")?;
        let tertiary = color("tertiary")?;
        let danger = color("danger")
            .or_else(|| color("error"))
            .unwrap_or(defaults.danger);

        let sidebar_bg = color("sidebar_bg").unwrap_or(bg);
        let surface = color("surface").unwrap_or(sidebar_bg);
        let card_bg = color("card_bg").unwrap_or_else(|| mix(bg, fg, 0.03));
        let card_hover = color("card_hover").unwrap_or_else(|| mix(card_bg, fg, 0.045));
        let border = color("border")
            .or_else(|| color("muted"))
            .unwrap_or_else(|| mix(bg, fg, 0.22));
        let fg_muted = color("fg_muted").unwrap_or_else(|| mix(bg, fg, 0.65));

        let profiles = [
            color("profile_green").unwrap_or(defaults.profiles[0]),
            color("profile_blue").unwrap_or(defaults.profiles[1]),
            color("profile_red").unwrap_or(defaults.profiles[2]),
        ];

        Some(Self {
            bg,
            sidebar_bg,
            surface,
            card_bg,
            card_hover,
            border,
            fg,
            fg_muted,
            accent,
            accent_hover,
            accent_fg,
            secondary,
            tertiary,
            profiles,
            danger,
            danger_bg: color("danger_bg").unwrap_or(defaults.danger_bg),
            danger_fg: color("danger_fg").unwrap_or(defaults.danger_fg),
        })
    }

    pub fn is_light(&self) -> bool {
        relative_luminance(self.bg) > 0.45
    }

    /// Luminance-aware tonal separation for window chrome (header bar) when
    /// Matugen emits `surface` / `sidebar_bg` identical to `bg`.
    pub fn chrome_bg(&self) -> Color {
        let distinct = |candidate: Color| {
            (candidate.r - self.bg.r)
                .abs()
                .max((candidate.g - self.bg.g).abs())
                .max((candidate.b - self.bg.b).abs())
                >= 0.015
        };

        if distinct(self.sidebar_bg) {
            self.sidebar_bg
        } else if distinct(self.surface) {
            self.surface
        } else if self.is_light() {
            mix(self.bg, Color::BLACK, 0.032)
        } else {
            mix(self.bg, self.fg, 0.022)
        }
    }

    /// Subtle stepped fill for buttons and controls nested inside cards so they
    /// stay visually distinct from their parent `card_bg` surface.
    pub fn control_bg(&self) -> Color {
        if self.is_light() {
            mix(self.card_bg, Color::BLACK, 0.038)
        } else {
            mix(self.card_bg, self.fg, 0.048)
        }
    }

    /// Calibrated hover surface with a clear tonal delta over both `card_bg`
    /// and `control_bg` in dark and light Matugen palettes.
    pub fn control_hover(&self) -> Color {
        if self.is_light() {
            mix(self.card_bg, Color::BLACK, 0.088)
        } else {
            mix(self.card_bg, self.fg, 0.105)
        }
    }

    /// Crisp subtle border lift applied to interactive controls on hover.
    pub fn hover_border(&self) -> Color {
        mix(
            self.surface_border(),
            self.accent,
            if self.is_light() { 0.44 } else { 0.38 },
        )
    }

    pub fn grid_line(&self) -> Color {
        mix(
            self.bg,
            self.border,
            if self.is_light() { 0.36 } else { 0.30 },
        )
    }

    pub fn grid_line_subtle(&self) -> Color {
        mix(
            self.bg,
            self.border,
            if self.is_light() { 0.18 } else { 0.14 },
        )
    }

    pub fn surface_border(&self) -> Color {
        mix(
            self.bg,
            self.border,
            if self.is_light() { 0.55 } else { 0.48 },
        )
    }

    pub fn selected_tint(&self) -> Color {
        mix(
            self.bg,
            self.accent,
            if self.is_light() { 0.18 } else { 0.14 },
        )
    }

    pub fn hover_tint(&self) -> Color {
        mix(
            self.bg,
            self.fg,
            if self.is_light() { 0.075 } else { 0.065 },
        )
    }

    pub fn muted_fg(&self) -> Color {
        mix(self.bg, self.fg_muted, 0.50)
    }

    pub fn input_bg(&self) -> Color {
        if self.is_light() {
            mix(self.card_bg, Color::BLACK, 0.045)
        } else {
            mix(self.bg, Color::BLACK, 0.28)
        }
    }

    pub fn backdrop(&self) -> Color {
        if self.is_light() {
            Color::from_rgba(0.05, 0.06, 0.09, 0.34)
        } else {
            Color::from_rgba(0.02, 0.03, 0.05, 0.62)
        }
    }

    pub fn progress_track(&self) -> Color {
        if self.is_light() {
            mix(self.card_bg, self.border, 0.26)
        } else {
            mix(self.card_bg, self.fg, 0.10)
        }
    }

    pub fn progress_fill(&self, completed: bool) -> Color {
        if completed {
            self.profiles[0]
        } else {
            self.accent
        }
    }

    pub fn ringing_bg(&self) -> Color {
        mix(
            self.card_bg,
            self.tertiary,
            if self.is_light() { 0.20 } else { 0.16 },
        )
    }

    pub fn ringing_border(&self) -> Color {
        mix(self.card_bg, self.tertiary, 0.68)
    }

    pub fn fastest_lap_color(&self) -> Color {
        if self.is_light() {
            mix(self.profiles[0], Color::BLACK, 0.35)
        } else {
            self.profiles[0]
        }
    }

    pub fn slowest_lap_color(&self) -> Color {
        if self.is_light() {
            mix(saturate(self.danger, 1.2), Color::BLACK, 0.25)
        } else {
            self.danger
        }
    }

    pub fn day_cue_color(&self) -> Color {
        if self.is_light() {
            mix(self.tertiary, Color::BLACK, 0.25)
        } else {
            self.tertiary
        }
    }

    pub fn night_cue_color(&self) -> Color {
        if self.is_light() {
            mix(self.secondary, Color::BLACK, 0.25)
        } else {
            self.secondary
        }
    }

    /// Returns `(pill_bg, cue_fg)` harmonized with Matugen for Dawn, Day, Dusk, and Night.
    pub fn day_phase_colors(&self, phase: DayPhase) -> (Color, Color) {
        let tint_strength = if self.is_light() { 0.18 } else { 0.15 };
        let fg_adjust = |c: Color| {
            if self.is_light() {
                mix(c, Color::BLACK, 0.28)
            } else {
                c
            }
        };

        match phase {
            DayPhase::Dawn => {
                let tone = mix(self.tertiary, self.accent, 0.28);
                (mix(self.card_bg, tone, tint_strength), fg_adjust(tone))
            }
            DayPhase::Day => (
                mix(self.card_bg, self.tertiary, tint_strength),
                self.day_cue_color(),
            ),
            DayPhase::Dusk => {
                let tone = mix(self.tertiary, self.secondary, 0.56);
                (mix(self.card_bg, tone, tint_strength), fg_adjust(tone))
            }
            DayPhase::Night => (
                mix(self.card_bg, self.secondary, tint_strength),
                self.night_cue_color(),
            ),
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn light_theme_fixture() -> AppTheme {
        AppTheme {
            bg: Color::from_rgb8(245, 246, 250),
            sidebar_bg: Color::from_rgb8(245, 246, 250),
            surface: Color::from_rgb8(245, 246, 250),
            card_bg: Color::from_rgb8(255, 255, 255),
            card_hover: Color::from_rgb8(236, 238, 245),
            fg: Color::from_rgb8(24, 26, 32),
            fg_muted: Color::from_rgb8(90, 94, 108),
            ..AppTheme::default()
        }
    }

    #[test]
    fn theme_stamp_skips_unchanged_detects_atomic_replace_and_retries_malformed() {
        let root =
            std::env::temp_dir().join(format!("dusky-clock-theme-stamp-{}", std::process::id()));
        let _ = fs::remove_dir_all(&root);
        fs::create_dir_all(&root).unwrap();
        let palette = root.join("dusky.json");
        let tmp = root.join("dusky.json.tmp");

        let v1 = r##"{"bg":"#112233","fg":"#eeeeee","accent":"#aabbcc","secondary":"#778899","tertiary":"#8899aa"}"##;
        let v2 = r##"{"bg":"#445566","fg":"#eeeeee","accent":"#aabbcc","secondary":"#778899","tertiary":"#8899aa"}"##;
        assert_eq!(v1.len(), v2.len());

        fs::write(&palette, v1).unwrap();
        let (theme1, stamp1) = AppTheme::load_path_if_changed(&palette, None).unwrap();
        assert_eq!(theme1.bg, Color::from_rgb8(0x11, 0x22, 0x33));
        assert!(!theme1.is_light());

        assert!(AppTheme::load_path_if_changed(&palette, Some(&stamp1)).is_none());

        fs::write(&tmp, "{").unwrap();
        fs::rename(&tmp, &palette).unwrap();
        assert!(AppTheme::load_path_if_changed(&palette, Some(&stamp1)).is_none());

        fs::write(&tmp, v2).unwrap();
        fs::rename(&tmp, &palette).unwrap();
        let (theme2, stamp2) = AppTheme::load_path_if_changed(&palette, Some(&stamp1)).unwrap();
        assert_eq!(theme2.bg, Color::from_rgb8(0x44, 0x55, 0x66));
        assert_ne!(stamp1, stamp2);
        assert!(AppTheme::load_path_if_changed(&palette, Some(&stamp2)).is_none());

        let _ = fs::remove_dir_all(&root);
    }

    #[test]
    fn hex_conversion_and_contrast_helpers_work() {
        let color = hex_to_color("#afc6ff").unwrap();
        assert_eq!(color_to_hex(color), "#afc6ff");
        assert!(hex_to_color("bad").is_none());
        assert_eq!(contrasting_fg(Color::WHITE), Color::from_rgb8(14, 16, 22));
        assert_eq!(
            contrasting_fg(Color::BLACK),
            Color::from_rgb8(244, 246, 250)
        );
    }

    #[test]
    fn calibrated_surfaces_separate_flat_palettes_in_dark_and_light() {
        let dark = AppTheme::default();
        assert_ne!(dark.chrome_bg(), dark.bg);
        assert_ne!(dark.progress_track(), dark.card_bg);
        assert_eq!(dark.progress_fill(false), dark.accent);
        assert_eq!(dark.progress_fill(true), dark.profiles[0]);

        let light = light_theme_fixture();
        assert!(light.is_light());
        assert_ne!(light.chrome_bg(), light.bg);
        assert_ne!(light.progress_track(), light.card_bg);
    }

    #[test]
    fn control_hover_and_day_phase_helpers_step_cleanly_in_dark_and_light() {
        for theme in [AppTheme::default(), light_theme_fixture()] {
            assert_ne!(theme.control_bg(), theme.card_bg);
            assert_ne!(theme.control_hover(), theme.control_bg());
            assert_ne!(theme.hover_border(), theme.surface_border());

            let dark_lum_card = relative_luminance(theme.card_bg);
            let lum_ctrl = relative_luminance(theme.control_bg());
            let lum_hover = relative_luminance(theme.control_hover());
            if theme.is_light() {
                assert!(lum_hover < lum_ctrl && lum_ctrl < dark_lum_card);
            } else {
                assert!(lum_hover > lum_ctrl && lum_ctrl > dark_lum_card);
            }

            let dawn = theme.day_phase_colors(DayPhase::Dawn);
            let day = theme.day_phase_colors(DayPhase::Day);
            let dusk = theme.day_phase_colors(DayPhase::Dusk);
            let night = theme.day_phase_colors(DayPhase::Night);

            for (bg, fg) in [dawn, day, dusk, night] {
                assert_ne!(bg, theme.card_bg);
                assert_ne!(fg, bg);
            }
            assert_ne!(day.1, night.1);
            assert_ne!(dawn.1, dusk.1);
        }
    }
}
