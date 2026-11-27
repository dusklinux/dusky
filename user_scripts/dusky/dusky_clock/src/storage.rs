//! Atomic JSON persistence for Dusky Clock under `$XDG_DATA_HOME/dusky/dusky_clock/state.json`.
//!
//! Writes serialize to a sibling temporary file, flush and `sync_all()`, and
//! atomically `rename()` into place. Malformed files are quarantined to
//! `state.json.corrupt.<unix_ts>` so startup always recovers cleanly without
//! silently destroying user data.

use crate::model::ClockTab;
use serde::{Deserialize, Serialize};
use std::env;
use std::fs::{self, File};
use std::io::Write;
use std::path::{Path, PathBuf};
use std::sync::atomic::{AtomicU64, Ordering};
use std::time::{SystemTime, UNIX_EPOCH};

pub const SCHEMA_VERSION: u32 = 1;
pub const DEFAULT_SNOOZE_MINUTES: u16 = 9;

static SAVE_SEQ: AtomicU64 = AtomicU64::new(0);

fn default_schema_version() -> u32 {
    SCHEMA_VERSION
}

fn default_true() -> bool {
    true
}

fn default_snooze_minutes() -> u16 {
    DEFAULT_SNOOZE_MINUTES
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct SavedWorldZone {
    pub tz_id: String,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub custom_label: Option<String>,
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct SavedAlarm {
    pub id: String,
    #[serde(default)]
    pub label: String,
    pub hour: u8,
    pub minute: u8,
    #[serde(default)]
    pub days: [bool; 7],
    #[serde(default = "default_true")]
    pub enabled: bool,
    #[serde(default = "default_true")]
    pub sound_enabled: bool,
    #[serde(default = "default_snooze_minutes")]
    pub snooze_minutes: u16,
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct SavedTimer {
    pub id: String,
    #[serde(default)]
    pub label: String,
    pub duration_secs: u64,
    #[serde(default = "default_true")]
    pub sound_enabled: bool,
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct PersistedState {
    #[serde(default = "default_schema_version")]
    pub schema_version: u32,
    #[serde(default = "default_true")]
    pub use_24h: bool,
    #[serde(default = "default_true")]
    pub sound_enabled: bool,
    #[serde(default)]
    pub active_tab: ClockTab,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub window_size: Option<(f32, f32)>,
    #[serde(default)]
    pub world_zones: Vec<SavedWorldZone>,
    #[serde(default)]
    pub alarms: Vec<SavedAlarm>,
    #[serde(default)]
    pub timers: Vec<SavedTimer>,
}

impl Default for PersistedState {
    fn default() -> Self {
        Self {
            schema_version: SCHEMA_VERSION,
            use_24h: true,
            sound_enabled: true,
            active_tab: ClockTab::World,
            window_size: None,
            world_zones: Vec::new(),
            alarms: Vec::new(),
            timers: Vec::new(),
        }
    }
}

impl PersistedState {
    fn sanitize(mut self) -> Self {
        self.schema_version = SCHEMA_VERSION;

        self.window_size = self
            .window_size
            .filter(|(w, h)| w.is_finite() && h.is_finite() && *w > 0.0 && *h > 0.0);

        self.world_zones.retain(|z| !z.tz_id.trim().is_empty());

        for alarm in &mut self.alarms {
            alarm.hour = alarm.hour.min(23);
            alarm.minute = alarm.minute.min(59);
            alarm.snooze_minutes = alarm.snooze_minutes.clamp(1, 120);
            if alarm.id.trim().is_empty() {
                alarm.id = uuid::Uuid::new_v4().to_string();
            }
        }

        self.timers.retain(|t| t.duration_secs > 0);
        for timer in &mut self.timers {
            if timer.id.trim().is_empty() {
                timer.id = uuid::Uuid::new_v4().to_string();
            }
        }

        self
    }
}

pub fn default_data_dir() -> PathBuf {
    if let Some(xdg) = env::var_os("XDG_DATA_HOME")
        .filter(|v| !v.is_empty())
        .map(PathBuf::from)
        .filter(|p| p.is_absolute())
    {
        return xdg.join("dusky/dusky_clock");
    }

    if let Some(home) = env::var_os("HOME").filter(|v| !v.is_empty()) {
        return PathBuf::from(home).join(".local/share/dusky/dusky_clock");
    }

    PathBuf::from(".local/share/dusky/dusky_clock")
}

pub fn resolve_data_dir(override_dir: Option<&Path>) -> PathBuf {
    override_dir
        .map(Path::to_path_buf)
        .unwrap_or_else(default_data_dir)
}

pub fn state_file_path(data_dir: &Path) -> PathBuf {
    data_dir.join("state.json")
}

/// Side-effect-free probe used before Iced creates the initial Wayland window.
pub fn load_saved_window_size(override_dir: Option<&Path>) -> Option<(f32, f32)> {
    let dir = resolve_data_dir(override_dir);
    let path = state_file_path(&dir);
    let raw = fs::read_to_string(path).ok()?;
    let state: PersistedState = serde_json::from_str(&raw).ok()?;
    state.sanitize().window_size
}

fn unix_timestamp_secs() -> u64 {
    SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .map(|d| d.as_secs())
        .unwrap_or(0)
}

fn quarantine_corrupt_file(path: &Path) -> Option<PathBuf> {
    let ts = unix_timestamp_secs();
    let base_name = path
        .file_name()
        .and_then(|n| n.to_str())
        .unwrap_or("state.json");
    let mut candidate = path.with_file_name(format!("{base_name}.corrupt.{ts}"));
    if candidate.exists() {
        let seq = SAVE_SEQ.fetch_add(1, Ordering::Relaxed);
        candidate = path.with_file_name(format!("{base_name}.corrupt.{ts}.{seq}"));
    }
    fs::rename(path, &candidate).ok().map(|()| candidate)
}

pub fn load_state(data_dir: &Path) -> PersistedState {
    let path = state_file_path(data_dir);
    let raw = match fs::read_to_string(&path) {
        Ok(raw) => raw,
        Err(err) if err.kind() == std::io::ErrorKind::NotFound => {
            return PersistedState::default();
        }
        Err(err) => {
            eprintln!("Warning: could not read {}: {err}", path.display());
            return PersistedState::default();
        }
    };

    match serde_json::from_str::<PersistedState>(&raw) {
        Ok(state) => state.sanitize(),
        Err(err) => {
            if let Some(backup) = quarantine_corrupt_file(&path) {
                eprintln!(
                    "Warning: malformed state in {} ({err}); quarantined to {}",
                    path.display(),
                    backup.display()
                );
            } else {
                eprintln!(
                    "Warning: malformed state in {} ({err}); starting with defaults",
                    path.display()
                );
            }
            PersistedState::default()
        }
    }
}

pub fn save_state(data_dir: &Path, state: &PersistedState) -> Result<(), String> {
    fs::create_dir_all(data_dir)
        .map_err(|e| format!("Could not create {}: {e}", data_dir.display()))?;

    let mut payload = serde_json::to_vec_pretty(state)
        .map_err(|e| format!("Could not serialize clock state: {e}"))?;
    payload.push(b'\n');

    let target = state_file_path(data_dir);
    let seq = SAVE_SEQ.fetch_add(1, Ordering::Relaxed);
    let tmp = data_dir.join(format!(".state.{}.{seq}.tmp", std::process::id()));

    let write_result = (|| -> std::io::Result<()> {
        let mut file = File::create(&tmp)?;
        file.write_all(&payload)?;
        file.flush()?;
        file.sync_all()?;
        fs::rename(&tmp, &target)?;
        Ok(())
    })();

    if let Err(err) = write_result {
        let _ = fs::remove_file(&tmp);
        return Err(format!("Could not write {}: {err}", target.display()));
    }

    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;

    fn temp_dir(label: &str) -> PathBuf {
        let dir = env::temp_dir().join(format!("dusky-clock-{label}-{}", uuid::Uuid::new_v4()));
        fs::create_dir_all(&dir).unwrap();
        dir
    }

    #[test]
    fn missing_state_returns_defaults() {
        let dir = temp_dir("missing");
        let loaded = load_state(&dir);
        assert_eq!(loaded, PersistedState::default());
        assert_eq!(load_saved_window_size(Some(&dir)), None);
        let _ = fs::remove_dir_all(&dir);
    }

    #[test]
    fn atomic_save_and_load_round_trip() {
        let dir = temp_dir("roundtrip");
        let state = PersistedState {
            schema_version: SCHEMA_VERSION,
            use_24h: false,
            sound_enabled: false,
            active_tab: ClockTab::Timers,
            window_size: Some((840.0, 610.0)),
            world_zones: vec![SavedWorldZone {
                tz_id: "Asia/Tokyo".into(),
                custom_label: Some("Tokyo HQ".into()),
            }],
            alarms: vec![SavedAlarm {
                id: "alarm-1".into(),
                label: "Morning Standup".into(),
                hour: 8,
                minute: 30,
                days: [true, true, true, true, true, false, false],
                enabled: true,
                sound_enabled: true,
                snooze_minutes: 9,
            }],
            timers: vec![SavedTimer {
                id: "timer-1".into(),
                label: "Tea".into(),
                duration_secs: 240,
                sound_enabled: true,
            }],
        };

        save_state(&dir, &state).unwrap();
        assert_eq!(load_state(&dir), state);
        assert_eq!(load_saved_window_size(Some(&dir)), Some((840.0, 610.0)));

        // Ensure no stray temp files remain after atomic rename.
        let entries: Vec<_> = fs::read_dir(&dir)
            .unwrap()
            .filter_map(Result::ok)
            .map(|e| e.file_name().to_string_lossy().into_owned())
            .collect();
        assert_eq!(entries, vec!["state.json"]);

        let _ = fs::remove_dir_all(&dir);
    }

    #[test]
    fn malformed_json_is_quarantined_and_defaults_loaded() {
        let dir = temp_dir("corrupt");
        let path = state_file_path(&dir);
        fs::write(&path, "{not valid json").unwrap();

        // Pre-window size probe must not mutate or crash.
        assert_eq!(load_saved_window_size(Some(&dir)), None);
        assert!(path.is_file());

        // Full load quarantines the corrupt file and returns defaults.
        let loaded = load_state(&dir);
        assert_eq!(loaded, PersistedState::default());
        assert!(!path.exists());

        let quarantined: Vec<_> = fs::read_dir(&dir)
            .unwrap()
            .filter_map(Result::ok)
            .map(|e| e.file_name().to_string_lossy().into_owned())
            .filter(|name| name.starts_with("state.json.corrupt."))
            .collect();
        assert_eq!(quarantined.len(), 1);

        let _ = fs::remove_dir_all(&dir);
    }

    #[test]
    fn sanitize_clamps_invalid_values() {
        let dir = temp_dir("sanitize");
        let raw = r#"{
            "window_size": [-100.0, 500.0],
            "world_zones": [{"tz_id": "   "}, {"tz_id": "UTC"}],
            "alarms": [{"id": "", "hour": 99, "minute": 75, "snooze_minutes": 0}],
            "timers": [{"id": "zero", "duration_secs": 0}, {"id": "", "duration_secs": 45}]
        }"#;
        fs::write(state_file_path(&dir), raw).unwrap();

        let loaded = load_state(&dir);
        assert_eq!(loaded.window_size, None);
        assert_eq!(loaded.world_zones.len(), 1);
        assert_eq!(loaded.alarms[0].hour, 23);
        assert_eq!(loaded.alarms[0].minute, 59);
        assert_eq!(loaded.alarms[0].snooze_minutes, 1);
        assert!(!loaded.alarms[0].id.is_empty());
        assert_eq!(loaded.timers.len(), 1);
        assert_eq!(loaded.timers[0].duration_secs, 45);
        assert!(!loaded.timers[0].id.is_empty());

        let _ = fs::remove_dir_all(&dir);
    }
}
