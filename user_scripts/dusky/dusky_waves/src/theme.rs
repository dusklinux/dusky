//! Dynamic Matugen color palette loader with dual-read compatibility and stat-gated reloads.
//!
//! Priority order preserves all prebaked Matugen pack manifests verbatim:
//! 1. `$XDG_CONFIG_HOME/matugen/generated/dusky_waves_colors.json`
//! 2. `$XDG_CONFIG_HOME/matugen/generated/dusky_visualizer_colors.json`
//! 3. `$XDG_CONFIG_HOME/matugen/generated/dusky.json`
//! 4. Built-in default palette.

use crate::config::xdg_config_dir;
use serde_json::Value;
use std::fs;
use std::os::unix::fs::MetadataExt;
use std::path::{Path, PathBuf};
use std::time::SystemTime;

/// Fixed number of stops in the visualizer color ramp.
pub const RAMP_LEN: usize = 6;

/// Filesystem metadata fingerprint used to skip redundant palette reads and detect atomic swaps.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct FileStamp {
    path: PathBuf,
    ino: u64,
    modified: Option<SystemTime>,
    len: u64,
}

impl FileStamp {
    /// Reads filesystem metadata for `path`, returning `None` if absent or unreadable.
    pub fn read(path: &Path) -> Option<Self> {
        let meta = fs::metadata(path).ok()?;
        if !meta.is_file() {
            return None;
        }
        Some(Self {
            path: path.to_path_buf(),
            ino: meta.ino(),
            modified: meta.modified().ok(),
            len: meta.len(),
        })
    }
}

/// Visualizer palette preserving the legacy artistic ramp order `(c1, c3, c2, c6, c4, c5)`.
#[derive(Debug, Clone, PartialEq)]
pub struct Colors {
    pub c1: String,
    pub c2: String,
    pub c3: String,
    pub c4: String,
    pub c5: String,
    pub c6: String,
    pub accent: String,
    ramp: [[f32; 4]; RAMP_LEN],
}

impl Default for Colors {
    fn default() -> Self {
        Self::from_hex_fields(
            "#ffb4ac".into(),
            "#f5b9a1".into(),
            "#fbb983".into(),
            "#93000e".into(),
            "#663c2a".into(),
            "#693c10".into(),
            "#ffb4ac".into(),
        )
    }
}

impl Colors {
    fn from_hex_fields(
        c1: String,
        c2: String,
        c3: String,
        c4: String,
        c5: String,
        c6: String,
        accent: String,
    ) -> Self {
        // Intentionally preserves the original artistic ramp stop order.
        let ramp = [
            hex_to_rgba(&c1, 1.0),
            hex_to_rgba(&c3, 1.0),
            hex_to_rgba(&c2, 1.0),
            hex_to_rgba(&c6, 1.0),
            hex_to_rgba(&c4, 1.0),
            hex_to_rgba(&c5, 1.0),
        ];
        Self {
            c1,
            c2,
            c3,
            c4,
            c5,
            c6,
            accent,
            ramp,
        }
    }

    /// Returns the 6-stop RGBA color ramp uploaded to GPU uniforms and sampled by software rendering.
    pub const fn ramp(&self) -> &[[f32; 4]; RAMP_LEN] {
        &self.ramp
    }

    /// Parses either visualizer-specific (`c1..c6`, `accent`) or universal `dusky.json` Matugen JSON.
    pub fn parse_json(raw: &str) -> Option<Self> {
        let value: Value = serde_json::from_str(raw).ok()?;
        let obj = value.as_object()?;
        let defaults = Self::default();

        let get_trimmed = |name: &str| -> Option<&str> {
            obj.iter()
                .find(|(k, _)| k.trim() == name)
                .and_then(|(_, v)| v.as_str())
        };

        let has_visualizer_keys = ["c1", "c2", "c3", "c4", "c5", "c6"]
            .iter()
            .any(|k| get_trimmed(k).is_some());

        if has_visualizer_keys {
            let pick = |name: &str, fallback: &str| -> String {
                get_trimmed(name)
                    .and_then(normalize_hex_color)
                    .unwrap_or_else(|| fallback.to_string())
            };
            return Some(Self::from_hex_fields(
                pick("c1", &defaults.c1),
                pick("c2", &defaults.c2),
                pick("c3", &defaults.c3),
                pick("c4", &defaults.c4),
                pick("c5", &defaults.c5),
                pick("c6", &defaults.c6),
                pick("accent", &defaults.accent),
            ));
        }

        // Universal `dusky.json` fallback: requires at least `accent`/`primary` and `bg`.
        let accent_hex = get_trimmed("accent")
            .or_else(|| get_trimmed("primary"))
            .and_then(normalize_hex_color)?;
        get_trimmed("bg").and_then(normalize_hex_color)?;
        let pick_any = |names: &[&str], fallback: &str| -> String {
            names
                .iter()
                .find_map(|n| get_trimmed(n).and_then(normalize_hex_color))
                .unwrap_or_else(|| fallback.to_string())
        };
        Some(Self::from_hex_fields(
            accent_hex.clone(),
            pick_any(&["secondary", "fg_muted"], &defaults.c2),
            pick_any(&["tertiary", "accent_hover"], &defaults.c3),
            pick_any(&["danger", "error", "danger_bg"], &defaults.c4),
            pick_any(&["border", "muted"], &defaults.c5),
            pick_any(&["card_bg", "surface", "bg"], &defaults.c6),
            accent_hex,
        ))
    }
}

/// Returns the Matugen generated directory monitored for palette changes.
pub fn matugen_generated_dir() -> PathBuf {
    xdg_config_dir().join("matugen").join("generated")
}

/// Ordered candidate Matugen files checked by [`ThemeLoader`].
pub fn candidate_paths(generated_dir: &Path) -> [PathBuf; 3] {
    [
        generated_dir.join("dusky_waves_colors.json"),
        generated_dir.join("dusky_visualizer_colors.json"),
        generated_dir.join("dusky.json"),
    ]
}

/// Stat-gated palette loader that preserves the last valid palette on partial or malformed writes.
#[derive(Debug, Clone)]
pub struct ThemeLoader {
    candidates: [PathBuf; 3],
    stamp: Option<FileStamp>,
    colors: Colors,
}

impl ThemeLoader {
    /// Creates a loader bound to `$XDG_CONFIG_HOME/matugen/generated` and performs an initial read.
    pub fn new() -> Self {
        Self::with_dir(&matugen_generated_dir())
    }

    /// Creates a loader bound to a custom directory (primarily for isolated tests).
    pub fn with_dir(generated_dir: &Path) -> Self {
        let mut loader = Self {
            candidates: candidate_paths(generated_dir),
            stamp: None,
            colors: Colors::default(),
        };
        let _ = loader.reload_if_changed();
        loader
    }

    /// Returns the currently active palette.
    pub const fn colors(&self) -> &Colors {
        &self.colors
    }

    /// Re-checks candidate files by stat fingerprint and reloads only when changed and valid.
    /// Returns `true` when the active colors changed.
    pub fn reload_if_changed(&mut self) -> bool {
        let active = self
            .candidates
            .iter()
            .find_map(|path| FileStamp::read(path).map(|stamp| (path.clone(), stamp)));

        let Some((path, stamp)) = active else {
            // Keep last valid colors if files are transiently absent during atomic swap.
            return false;
        };

        if self.stamp.as_ref() == Some(&stamp) {
            return false;
        }

        let Ok(raw) = fs::read_to_string(&path) else {
            return false;
        };
        let Some(parsed) = Colors::parse_json(&raw) else {
            return false;
        };

        let changed = parsed != self.colors;
        self.colors = parsed;
        self.stamp = Some(stamp);
        changed
    }
}

impl Default for ThemeLoader {
    fn default() -> Self {
        Self::new()
    }
}

/// Normalizes `#rgb`, `#rrggbb`, or `#rrggbbaa` (with optional `#`) into canonical lowercase hex.
pub fn normalize_hex_color(raw: &str) -> Option<String> {
    let trimmed = raw.trim().trim_start_matches('#');
    let expanded = if trimmed.len() == 3 {
        let mut out = String::with_capacity(6);
        for ch in trimmed.chars() {
            if !ch.is_ascii_hexdigit() {
                return None;
            }
            let low = ch.to_ascii_lowercase();
            out.push(low);
            out.push(low);
        }
        out
    } else if trimmed.len() == 6 || trimmed.len() == 8 {
        if !trimmed.bytes().all(|b| b.is_ascii_hexdigit()) {
            return None;
        }
        trimmed.to_ascii_lowercase()
    } else {
        return None;
    };
    Some(format!("#{expanded}"))
}

/// Converts a hex color string to normalized `[r, g, b, a]` in `0.0..=1.0`.
pub fn hex_to_rgba(raw: &str, alpha: f32) -> [f32; 4] {
    let Some(norm) = normalize_hex_color(raw) else {
        return [1.0, 1.0, 1.0, alpha.clamp(0.0, 1.0)];
    };
    let s = &norm[1..];
    let byte = |range: std::ops::Range<usize>| -> f32 {
        u8::from_str_radix(&s[range], 16).unwrap_or(255) as f32 / 255.0
    };
    let r = byte(0..2);
    let g = byte(2..4);
    let b = byte(4..6);
    let a = if s.len() == 8 {
        byte(6..8) * alpha
    } else {
        alpha
    };
    [r, g, b, a.clamp(0.0, 1.0)]
}

/// Linearly interpolates a 6-stop RGBA color ramp at normalized coordinate `t` in `[0, 1]`.
pub fn interpolate_ramp(ramp: &[[f32; 4]; RAMP_LEN], t: f32) -> [f32; 4] {
    let t = t.clamp(0.0, 0.999_999);
    let x = t * (RAMP_LEN - 1) as f32;
    let idx = (x.floor() as usize).min(RAMP_LEN - 2);
    let f = x - idx as f32;
    let a = ramp[idx];
    let b = ramp[idx + 1];
    [
        a[0] + (b[0] - a[0]) * f,
        a[1] + (b[1] - a[1]) * f,
        a[2] + (b[2] - a[2]) * f,
        a[3] + (b[3] - a[3]) * f,
    ]
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::env;
    use std::sync::atomic::{AtomicUsize, Ordering};

    static DIR_SEQ: AtomicUsize = AtomicUsize::new(0);

    fn temp_dir(label: &str) -> PathBuf {
        let id = DIR_SEQ.fetch_add(1, Ordering::Relaxed);
        let dir = env::temp_dir().join(format!(
            "dusky-waves-theme-{label}-{}-{id}",
            std::process::id()
        ));
        let _ = fs::remove_dir_all(&dir);
        fs::create_dir_all(&dir).unwrap();
        dir
    }

    #[test]
    fn hex_parsing_and_ramp_order_match_legacy() {
        assert_eq!(normalize_hex_color(" #AbC "), Some("#aabbcc".into()));
        assert_eq!(normalize_hex_color("#11223380"), Some("#11223380".into()));
        assert_eq!(normalize_hex_color("xyz"), None);

        let raw = r##"{
            " c1 ": " #ff0000 ",
            "c2": "#00ff00",
            "c3": "#0000ff",
            "c4": "#ffff00",
            "c5": "#00ffff",
            "c6": "#ff00ff",
            "accent": "#ffffff"
        }"##;
        let colors = Colors::parse_json(raw).unwrap();
        let ramp = colors.ramp();
        // Order: c1, c3, c2, c6, c4, c5
        assert_eq!(ramp[0], [1.0, 0.0, 0.0, 1.0]);
        assert_eq!(ramp[1], [0.0, 0.0, 1.0, 1.0]);
        assert_eq!(ramp[2], [0.0, 1.0, 0.0, 1.0]);
        assert_eq!(ramp[3], [1.0, 0.0, 1.0, 1.0]);
        assert_eq!(ramp[4], [1.0, 1.0, 0.0, 1.0]);
        assert_eq!(ramp[5], [0.0, 1.0, 1.0, 1.0]);

        let mid = interpolate_ramp(ramp, 0.1);
        assert!((mid[0] - 0.5).abs() < 1e-4 && (mid[2] - 0.5).abs() < 1e-4);
    }

    #[test]
    fn priority_stat_gating_and_malformed_retention() {
        let dir = temp_dir("priority");
        let dusky = dir.join("dusky.json");
        let legacy = dir.join("dusky_visualizer_colors.json");
        let waves = dir.join("dusky_waves_colors.json");

        fs::write(
            &dusky,
            r##"{"bg":"#101010","accent":"#112233","secondary":"#445566","tertiary":"#778899"}"##,
        )
        .unwrap();
        let mut loader = ThemeLoader::with_dir(&dir);
        assert_eq!(loader.colors().c1, "#112233");
        assert!(!loader.reload_if_changed());

        // Legacy visualizer colors take precedence over generic dusky.json.
        fs::write(
            &legacy,
            r##"{"c1":"#f5bc7c","c2":"#e0c1a3","c3":"#99cdee","c4":"#784e19","c5":"#5b452e","c6":"#245d79","accent":"#f5bc7c"}"##,
        )
        .unwrap();
        assert!(loader.reload_if_changed());
        assert_eq!(loader.colors().c1, "#f5bc7c");

        // Malformed higher-priority override must not clobber active valid palette.
        fs::write(&waves, "{broken").unwrap();
        assert!(!loader.reload_if_changed());
        assert_eq!(loader.colors().c1, "#f5bc7c");

        // Atomic replace of valid dusky_waves_colors.json immediately takes effect.
        let tmp = dir.join(".waves.tmp");
        fs::write(&tmp, r##"{"c1":"#abcdef","accent":"#abcdef"}"##).unwrap();
        fs::rename(&tmp, &waves).unwrap();
        assert!(loader.reload_if_changed());
        assert_eq!(loader.colors().c1, "#abcdef");
        assert!(!loader.reload_if_changed());

        // Deleting all files transiently retains last valid palette.
        fs::remove_file(&waves).unwrap();
        fs::remove_file(&legacy).unwrap();
        fs::remove_file(&dusky).unwrap();
        assert!(!loader.reload_if_changed());
        assert_eq!(loader.colors().c1, "#abcdef");

        let _ = fs::remove_dir_all(&dir);
    }
}
