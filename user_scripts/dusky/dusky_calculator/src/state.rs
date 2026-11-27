//! Lightweight atomic preference persistence for Dusky Calculator.
//!
//! Stores user preferences (mode, angle unit, base, word size, signedness,
//! history drawer state, and window size) in
//! `$XDG_STATE_HOME/dusky_calculator/state.json` (fallback
//! `~/.local/state/dusky_calculator/state.json`).

use crate::engine::{AngleUnit, CalcMode, NumBase, Signedness, WordSize};
use serde::{Deserialize, Serialize};
use std::path::{Path, PathBuf};
use std::{env, fs};

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
#[serde(default)]
pub struct PersistedState {
    pub mode: CalcMode,
    pub angle_unit: AngleUnit,
    pub base: NumBase,
    pub word_size: WordSize,
    pub signedness: Signedness,
    pub history_expanded: bool,
    pub win_width: Option<f32>,
    pub win_height: Option<f32>,
}

impl Default for PersistedState {
    fn default() -> Self {
        Self {
            mode: CalcMode::Basic,
            angle_unit: AngleUnit::Deg,
            base: NumBase::Dec,
            word_size: WordSize::W64,
            signedness: Signedness::Signed,
            history_expanded: false,
            win_width: None,
            win_height: None,
        }
    }
}

impl PersistedState {
    fn sanitized(mut self) -> Self {
        self.win_width = self
            .win_width
            .filter(|v| v.is_finite() && *v >= 200.0 && *v <= 8192.0);
        self.win_height = self
            .win_height
            .filter(|v| v.is_finite() && *v >= 200.0 && *v <= 8192.0);
        self
    }

    pub fn saved_window_size(&self) -> Option<(f32, f32)> {
        match (self.win_width, self.win_height) {
            (Some(w), Some(h)) => Some((w, h)),
            _ => None,
        }
    }
}

pub fn state_file_path() -> Option<PathBuf> {
    let base = env::var_os("XDG_STATE_HOME")
        .filter(|p| !p.is_empty())
        .map(PathBuf::from)
        .filter(|p| p.is_absolute())
        .or_else(|| {
            env::var_os("HOME")
                .filter(|h| !h.is_empty())
                .map(|h| PathBuf::from(h).join(".local/state"))
        })?;
    Some(base.join("dusky_calculator").join("state.json"))
}

pub fn load() -> PersistedState {
    let Some(path) = state_file_path() else {
        return PersistedState::default();
    };
    load_from(&path)
}

pub fn load_from(path: &Path) -> PersistedState {
    let Ok(raw) = fs::read_to_string(path) else {
        return PersistedState::default();
    };
    serde_json::from_str::<PersistedState>(&raw)
        .map(PersistedState::sanitized)
        .unwrap_or_default()
}

pub fn save(state: &PersistedState) -> Result<(), String> {
    let Some(path) = state_file_path() else {
        return Err(
            "Could not resolve state directory (neither XDG_STATE_HOME nor HOME set)".into(),
        );
    };
    save_to(&path, state)
}

pub fn save_to(path: &Path, state: &PersistedState) -> Result<(), String> {
    if let Some(parent) = path.parent() {
        fs::create_dir_all(parent)
            .map_err(|e| format!("Could not create {}: {e}", parent.display()))?;
    }
    let clean = state.clone().sanitized();
    let mut payload = serde_json::to_string_pretty(&clean)
        .map_err(|e| format!("Could not serialize state: {e}"))?;
    payload.push('\n');

    let file_name = path
        .file_name()
        .and_then(|n| n.to_str())
        .unwrap_or("state.json");
    let tmp_path = path.with_file_name(format!(".{file_name}.{}.tmp", std::process::id()));

    if let Err(e) = fs::write(&tmp_path, payload.as_bytes()) {
        let _ = fs::remove_file(&tmp_path);
        return Err(format!("Could not write {}: {e}", tmp_path.display()));
    }
    if let Err(e) = fs::rename(&tmp_path, path) {
        let _ = fs::remove_file(&tmp_path);
        return Err(format!("Could not replace {}: {e}", path.display()));
    }
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn state_round_trips_atomically_and_handles_corrupt_or_partial_files() {
        let root =
            std::env::temp_dir().join(format!("dusky-calculator-state-{}", std::process::id()));
        let _ = fs::remove_dir_all(&root);
        let path = root.join("nested/state.json");

        assert_eq!(load_from(&path), PersistedState::default());

        let custom = PersistedState {
            mode: CalcMode::Programmer,
            angle_unit: AngleUnit::Rad,
            base: NumBase::Hex,
            word_size: WordSize::W32,
            signedness: Signedness::Unsigned,
            history_expanded: true,
            win_width: Some(640.0),
            win_height: Some(610.0),
        };
        save_to(&path, &custom).unwrap();
        assert_eq!(load_from(&path), custom);

        fs::write(
            &path,
            r#"{"mode":"advanced","win_width":-50.0,"win_height":99999.0}"#,
        )
        .unwrap();
        let partial = load_from(&path);
        assert_eq!(partial.mode, CalcMode::Advanced);
        assert_eq!(partial.angle_unit, AngleUnit::Deg);
        assert_eq!(partial.win_width, None);
        assert_eq!(partial.win_height, None);

        fs::write(&path, "{not valid json").unwrap();
        assert_eq!(load_from(&path), PersistedState::default());

        let _ = fs::remove_dir_all(&root);
    }
}
