//! Atomic JSON persistence for Dusky Clock under `$XDG_DATA_HOME/dusky/dusky_clock/state.json`.
//!
//! Writes serialize to a sibling temporary file, flush and `sync_all()`, and
//! atomically `rename()` into place while holding an advisory exclusive lock on
//! sibling `state.lock`. Malformed files are quarantined to
//! `state.json.corrupt.<unix_ts>` so startup always recovers cleanly without
//! silently destroying user data.

use crate::model::ClockTab;
use crate::model::timer::MAX_TIMER_SECS;
use chrono::NaiveDate;
use serde::{Deserialize, Serialize};
use std::collections::HashSet;
use std::env;
use std::fs::{self, File, OpenOptions};
use std::io::Write;
use std::path::{Path, PathBuf};
use std::sync::atomic::{AtomicU64, Ordering};
use std::time::{SystemTime, UNIX_EPOCH};

pub const SCHEMA_VERSION: u32 = 2;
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

fn is_false(v: &bool) -> bool {
    !*v
}

/// Returns current wall-clock UTC time in milliseconds since UNIX epoch.
pub fn current_unix_ms() -> i64 {
    SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .map(|d| d.as_millis().min(i64::MAX as u128) as i64)
        .unwrap_or(0)
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct SavedWorldZone {
    pub tz_id: String,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub custom_label: Option<String>,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
pub struct SavedMinuteStamp {
    pub year: i32,
    pub month: u32,
    pub day: u32,
    pub hour: u8,
    pub minute: u8,
}

impl SavedMinuteStamp {
    pub fn from_date_hm(date: NaiveDate, hour: u8, minute: u8) -> Self {
        use chrono::Datelike;
        Self {
            year: date.year(),
            month: date.month(),
            day: date.day(),
            hour: hour.min(23),
            minute: minute.min(59),
        }
    }

    pub fn to_date_hm(self) -> Option<(NaiveDate, u8, u8)> {
        if self.hour > 23 || self.minute > 59 {
            return None;
        }
        let date = NaiveDate::from_ymd_opt(self.year, self.month, self.day)?;
        Some((date, self.hour, self.minute))
    }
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
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub snoozed_until_unix_ms: Option<i64>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub last_triggered_minute: Option<SavedMinuteStamp>,
    #[serde(default, skip_serializing_if = "is_false")]
    pub missed: bool,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub one_shot_target_unix_ms: Option<i64>,
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct SavedRingingAlarm {
    pub alarm_id: String,
    #[serde(default)]
    pub label: String,
    pub hour: u8,
    pub minute: u8,
    #[serde(default = "default_true")]
    pub sound_enabled: bool,
    #[serde(default = "default_snooze_minutes")]
    pub snooze_minutes: u16,
    #[serde(default, skip_serializing_if = "is_false")]
    pub is_snooze_followup: bool,
    pub ringing_since_unix_ms: i64,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq, Default, Serialize, Deserialize)]
#[serde(tag = "kind", rename_all = "snake_case")]
pub enum SavedTimerState {
    #[default]
    Idle,
    Paused {
        remaining_ms: u64,
    },
    Running {
        target_unix_ms: i64,
    },
    Completed {
        completed_unix_ms: i64,
    },
}

impl SavedTimerState {
    pub fn is_idle(&self) -> bool {
        matches!(self, Self::Idle)
    }
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct SavedTimer {
    pub id: String,
    #[serde(default)]
    pub label: String,
    #[serde(alias = "initial_secs")]
    pub duration_secs: u64,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub effective_total_secs: Option<u64>,
    #[serde(default = "default_true")]
    pub sound_enabled: bool,
    #[serde(default, skip_serializing_if = "SavedTimerState::is_idle")]
    pub state: SavedTimerState,
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct SavedCompletedTimerNotice {
    pub timer_id: String,
    #[serde(default)]
    pub label: String,
    pub initial_secs: u64,
    #[serde(default = "default_true")]
    pub sound_enabled: bool,
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct SavedLap {
    pub number: usize,
    pub lap_duration_ms: u64,
    pub total_duration_ms: u64,
}

#[derive(Debug, Clone, PartialEq, Eq, Default, Serialize, Deserialize)]
pub struct SavedStopwatch {
    #[serde(default)]
    pub accumulated_ms: u64,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub started_unix_ms: Option<i64>,
    #[serde(default, skip_serializing_if = "Vec::is_empty")]
    pub laps: Vec<SavedLap>,
}

impl SavedStopwatch {
    pub fn is_default_idle(&self) -> bool {
        self.accumulated_ms == 0 && self.started_unix_ms.is_none() && self.laps.is_empty()
    }
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct PersistedState {
    #[serde(default = "default_schema_version")]
    pub schema_version: u32,
    #[serde(default)]
    pub revision: u64,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub last_evaluated_unix_ms: Option<i64>,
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
    #[serde(default, skip_serializing_if = "Vec::is_empty")]
    pub ringing_alarms: Vec<SavedRingingAlarm>,
    #[serde(default, skip_serializing_if = "SavedStopwatch::is_default_idle")]
    pub stopwatch: SavedStopwatch,
    #[serde(default)]
    pub timers: Vec<SavedTimer>,
    #[serde(default, skip_serializing_if = "Vec::is_empty")]
    pub completed_notices: Vec<SavedCompletedTimerNotice>,
}

impl Default for PersistedState {
    fn default() -> Self {
        Self {
            schema_version: SCHEMA_VERSION,
            revision: 0,
            last_evaluated_unix_ms: None,
            use_24h: true,
            sound_enabled: true,
            active_tab: ClockTab::World,
            window_size: None,
            world_zones: Vec::new(),
            alarms: Vec::new(),
            ringing_alarms: Vec::new(),
            stopwatch: SavedStopwatch::default(),
            timers: Vec::new(),
            completed_notices: Vec::new(),
        }
    }
}

impl PersistedState {
    pub fn sanitize(mut self) -> Self {
        self.schema_version = SCHEMA_VERSION;

        self.last_evaluated_unix_ms = self.last_evaluated_unix_ms.filter(|&ts| ts > 0);

        self.window_size = self
            .window_size
            .filter(|(w, h)| w.is_finite() && h.is_finite() && *w > 0.0 && *h > 0.0);

        self.world_zones.retain(|z| !z.tz_id.trim().is_empty());

        let mut alarm_ids = HashSet::with_capacity(self.alarms.len());
        for alarm in &mut self.alarms {
            alarm.hour = alarm.hour.min(23);
            alarm.minute = alarm.minute.min(59);
            alarm.snooze_minutes = alarm.snooze_minutes.clamp(1, 120);
            if alarm.id.trim().is_empty() {
                alarm.id = uuid::Uuid::new_v4().to_string();
            }
            alarm.snoozed_until_unix_ms = alarm.snoozed_until_unix_ms.filter(|&ts| ts > 0);
            alarm.one_shot_target_unix_ms = alarm.one_shot_target_unix_ms.filter(|&ts| ts > 0);
            alarm.last_triggered_minute = alarm
                .last_triggered_minute
                .filter(|stamp| stamp.to_date_hm().is_some());
            alarm_ids.insert(alarm.id.clone());
        }

        let mut seen_ringing = HashSet::new();
        self.ringing_alarms.retain_mut(|ringing| {
            if !alarm_ids.contains(&ringing.alarm_id)
                || !seen_ringing.insert(ringing.alarm_id.clone())
            {
                return false;
            }
            ringing.hour = ringing.hour.min(23);
            ringing.minute = ringing.minute.min(59);
            ringing.snooze_minutes = ringing.snooze_minutes.clamp(1, 120);
            ringing.ringing_since_unix_ms > 0
        });

        self.stopwatch.started_unix_ms = self.stopwatch.started_unix_ms.filter(|&ts| ts > 0);
        let mut clean_laps = Vec::with_capacity(self.stopwatch.laps.len());
        let mut prev_total = 0u64;
        for lap in self.stopwatch.laps.drain(..) {
            if lap.total_duration_ms < prev_total {
                continue;
            }
            let lap_dur = lap.total_duration_ms.saturating_sub(prev_total);
            prev_total = lap.total_duration_ms;
            clean_laps.push(SavedLap {
                number: clean_laps.len() + 1,
                lap_duration_ms: lap_dur,
                total_duration_ms: lap.total_duration_ms,
            });
        }
        self.stopwatch.laps = clean_laps;

        let max_timer_ms = MAX_TIMER_SECS.saturating_mul(1000);
        self.timers
            .retain(|t| t.duration_secs > 0 && t.duration_secs <= MAX_TIMER_SECS);
        let mut timer_ids = HashSet::with_capacity(self.timers.len());
        for timer in &mut self.timers {
            if timer.id.trim().is_empty() {
                timer.id = uuid::Uuid::new_v4().to_string();
            }
            timer.effective_total_secs = timer
                .effective_total_secs
                .map(|eff| eff.clamp(timer.duration_secs, MAX_TIMER_SECS));
            timer.state = match timer.state {
                SavedTimerState::Idle => SavedTimerState::Idle,
                SavedTimerState::Paused { remaining_ms } => {
                    if remaining_ms == 0 {
                        SavedTimerState::Idle
                    } else {
                        SavedTimerState::Paused {
                            remaining_ms: remaining_ms.min(max_timer_ms),
                        }
                    }
                }
                SavedTimerState::Running { target_unix_ms } => {
                    if target_unix_ms <= 0 {
                        SavedTimerState::Idle
                    } else {
                        SavedTimerState::Running { target_unix_ms }
                    }
                }
                SavedTimerState::Completed { completed_unix_ms } => SavedTimerState::Completed {
                    completed_unix_ms: completed_unix_ms.max(0),
                },
            };
            timer_ids.insert(timer.id.clone());
        }

        let mut seen_notices = HashSet::new();
        self.completed_notices.retain(|notice| {
            timer_ids.contains(&notice.timer_id)
                && notice.initial_secs > 0
                && seen_notices.insert(notice.timer_id.clone())
        });

        self
    }
}

/// Returns `true` when background daemon monitoring is required:
/// at least one enabled alarm, snoozed alarm, ringing alarm, or running timer.
/// Stopwatch activity and idle/paused/completed timers do NOT require the daemon.
pub fn needs_background_service(state: &PersistedState) -> bool {
    let any_active_alarm = state
        .alarms
        .iter()
        .any(|a| a.enabled || a.snoozed_until_unix_ms.is_some());
    let any_ringing = !state.ringing_alarms.is_empty();
    let any_running_timer = state
        .timers
        .iter()
        .any(|t| matches!(t.state, SavedTimerState::Running { .. }));

    any_active_alarm || any_ringing || any_running_timer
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

pub fn state_lock_path(data_dir: &Path) -> PathBuf {
    data_dir.join("state.lock")
}

pub struct StateLockGuard {
    _file: File,
}

/// Acquires a blocking exclusive advisory lock on `data_dir/state.lock`.
pub fn acquire_state_lock(data_dir: &Path) -> Result<StateLockGuard, String> {
    fs::create_dir_all(data_dir)
        .map_err(|e| format!("Could not create {}: {e}", data_dir.display()))?;
    let lock_path = state_lock_path(data_dir);
    let file = OpenOptions::new()
        .read(true)
        .write(true)
        .create(true)
        .truncate(false)
        .open(&lock_path)
        .map_err(|e| format!("Could not open {}: {e}", lock_path.display()))?;
    file.lock()
        .map_err(|e| format!("Could not lock {}: {e}", lock_path.display()))?;
    Ok(StateLockGuard { _file: file })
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

fn load_state_unlocked(data_dir: &Path) -> PersistedState {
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

fn save_state_unlocked(data_dir: &Path, state: &PersistedState) -> Result<(), String> {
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

/// Loads `state.json` under `state.lock`, guaranteeing cross-process consistency.
pub fn load_state(data_dir: &Path) -> PersistedState {
    if !state_file_path(data_dir).exists() {
        return PersistedState::default();
    }
    let _lock = acquire_state_lock(data_dir).ok();
    load_state_unlocked(data_dir)
}

/// Atomically persists `state.json` under `state.lock`.
pub fn save_state(data_dir: &Path, state: &PersistedState) -> Result<(), String> {
    let _lock = acquire_state_lock(data_dir)?;
    save_state_unlocked(data_dir, state)
}

/// Executes a locked read-modify-write transaction on `state.json`.
///
/// The closure returns `(should_save, output)`. When `should_save` is `true`,
/// `state.revision` is incremented and `state.json` is atomically updated before
/// releasing `state.lock`.
pub fn update_state_locked<F, R>(data_dir: &Path, mutate: F) -> Result<(PersistedState, R), String>
where
    F: FnOnce(&mut PersistedState) -> (bool, R),
{
    let _lock = acquire_state_lock(data_dir)?;
    let mut state = load_state_unlocked(data_dir);
    let (should_save, output) = mutate(&mut state);
    if should_save {
        state.schema_version = SCHEMA_VERSION;
        state.revision = state.revision.saturating_add(1);
        save_state_unlocked(data_dir, &state)?;
    }
    Ok((state, output))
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
            revision: 7,
            last_evaluated_unix_ms: Some(1_764_260_000_000),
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
                snoozed_until_unix_ms: Some(1_764_260_540_000),
                last_triggered_minute: Some(SavedMinuteStamp {
                    year: 2026,
                    month: 11,
                    day: 27,
                    hour: 8,
                    minute: 30,
                }),
                missed: false,
                one_shot_target_unix_ms: None,
            }],
            ringing_alarms: vec![SavedRingingAlarm {
                alarm_id: "alarm-1".into(),
                label: "Morning Standup".into(),
                hour: 8,
                minute: 30,
                sound_enabled: true,
                snooze_minutes: 9,
                is_snooze_followup: false,
                ringing_since_unix_ms: 1_764_260_000_000,
            }],
            stopwatch: SavedStopwatch {
                accumulated_ms: 12_340,
                started_unix_ms: Some(1_764_260_000_000),
                laps: vec![
                    SavedLap {
                        number: 1,
                        lap_duration_ms: 5_000,
                        total_duration_ms: 5_000,
                    },
                    SavedLap {
                        number: 2,
                        lap_duration_ms: 7_340,
                        total_duration_ms: 12_340,
                    },
                ],
            },
            timers: vec![SavedTimer {
                id: "timer-1".into(),
                label: "Tea".into(),
                duration_secs: 240,
                effective_total_secs: Some(300),
                sound_enabled: true,
                state: SavedTimerState::Running {
                    target_unix_ms: 1_764_260_240_000,
                },
            }],
            completed_notices: vec![SavedCompletedTimerNotice {
                timer_id: "timer-1".into(),
                label: "Tea".into(),
                initial_secs: 240,
                sound_enabled: true,
            }],
        };

        save_state(&dir, &state).unwrap();
        assert_eq!(load_state(&dir), state);
        assert_eq!(load_saved_window_size(Some(&dir)), Some((840.0, 610.0)));

        // Ensure no stray temp files remain after atomic rename.
        let mut entries: Vec<_> = fs::read_dir(&dir)
            .unwrap()
            .filter_map(Result::ok)
            .map(|e| e.file_name().to_string_lossy().into_owned())
            .collect();
        entries.sort();
        assert_eq!(entries, vec!["state.json", "state.lock"]);

        let _ = fs::remove_dir_all(&dir);
    }

    #[test]
    fn v1_state_deserializes_cleanly_without_quarantine() {
        let dir = temp_dir("v1-compat");
        let v1_json = r#"{
            "schema_version": 1,
            "use_24h": true,
            "sound_enabled": true,
            "active_tab": "alarms",
            "window_size": [780.0, 580.0],
            "world_zones": [{"tz_id": "UTC"}],
            "alarms": [{
                "id": "a1",
                "label": "Wake",
                "hour": 7,
                "minute": 0,
                "days": [false, false, false, false, false, false, false],
                "enabled": true,
                "sound_enabled": true,
                "snooze_minutes": 9
            }],
            "timers": [{
                "id": "t1",
                "label": "Coffee",
                "duration_secs": 180,
                "sound_enabled": true
            }]
        }"#;
        fs::write(state_file_path(&dir), v1_json).unwrap();

        let loaded = load_state(&dir);
        assert_eq!(loaded.schema_version, SCHEMA_VERSION);
        assert_eq!(loaded.revision, 0);
        assert_eq!(loaded.alarms.len(), 1);
        assert_eq!(loaded.alarms[0].snoozed_until_unix_ms, None);
        assert!(!loaded.alarms[0].missed);
        assert_eq!(loaded.timers.len(), 1);
        assert_eq!(loaded.timers[0].duration_secs, 180);
        assert_eq!(loaded.timers[0].state, SavedTimerState::Idle);
        assert!(loaded.stopwatch.is_default_idle());
        assert!(state_file_path(&dir).is_file());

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
            "alarms": [{
                "id": "",
                "hour": 99,
                "minute": 75,
                "snooze_minutes": 0,
                "last_triggered_minute": {"year": 2026, "month": 13, "day": 45, "hour": 8, "minute": 0}
            }],
            "ringing_alarms": [{
                "alarm_id": "nonexistent",
                "label": "Ghost",
                "hour": 7,
                "minute": 0,
                "ringing_since_unix_ms": 1700000000000
            }],
            "timers": [
                {"id": "zero", "duration_secs": 0},
                {"id": "", "duration_secs": 45, "effective_total_secs": 10, "state": {"kind": "paused", "remaining_ms": 0}}
            ],
            "completed_notices": [
                {"timer_id": "orphan", "label": "Orphan", "initial_secs": 60}
            ]
        }"#;
        fs::write(state_file_path(&dir), raw).unwrap();

        let loaded = load_state(&dir);
        assert_eq!(loaded.window_size, None);
        assert_eq!(loaded.world_zones.len(), 1);
        assert_eq!(loaded.alarms[0].hour, 23);
        assert_eq!(loaded.alarms[0].minute, 59);
        assert_eq!(loaded.alarms[0].snooze_minutes, 1);
        assert_eq!(loaded.alarms[0].last_triggered_minute, None);
        assert!(!loaded.alarms[0].id.is_empty());
        assert!(loaded.ringing_alarms.is_empty());
        assert_eq!(loaded.timers.len(), 1);
        assert_eq!(loaded.timers[0].duration_secs, 45);
        assert_eq!(loaded.timers[0].effective_total_secs, Some(45));
        assert_eq!(loaded.timers[0].state, SavedTimerState::Idle);
        assert!(!loaded.timers[0].id.is_empty());
        assert!(loaded.completed_notices.is_empty());

        let _ = fs::remove_dir_all(&dir);
    }

    #[test]
    fn needs_background_service_predicate_matches_specification() {
        let mut state = PersistedState::default();
        assert!(!needs_background_service(&state));

        // Running stopwatch does NOT require daemon.
        state.stopwatch.started_unix_ms = Some(1_764_260_000_000);
        assert!(!needs_background_service(&state));

        // Paused or completed timers do NOT require daemon.
        state.timers.push(SavedTimer {
            id: "t1".into(),
            label: "Tea".into(),
            duration_secs: 180,
            effective_total_secs: None,
            sound_enabled: true,
            state: SavedTimerState::Paused {
                remaining_ms: 90_000,
            },
        });
        assert!(!needs_background_service(&state));

        // Running timer DOES require daemon.
        state.timers[0].state = SavedTimerState::Running {
            target_unix_ms: 1_764_260_180_000,
        };
        assert!(needs_background_service(&state));
        state.timers[0].state = SavedTimerState::Completed {
            completed_unix_ms: 1_764_260_180_000,
        };
        assert!(!needs_background_service(&state));

        // Disabled unsnoozed alarm does NOT require daemon.
        state.alarms.push(SavedAlarm {
            id: "a1".into(),
            label: "Wake".into(),
            hour: 7,
            minute: 0,
            days: [false; 7],
            enabled: false,
            sound_enabled: true,
            snooze_minutes: 9,
            snoozed_until_unix_ms: None,
            last_triggered_minute: None,
            missed: false,
            one_shot_target_unix_ms: None,
        });
        assert!(!needs_background_service(&state));

        // Snoozed disabled one-shot alarm DOES require daemon.
        state.alarms[0].snoozed_until_unix_ms = Some(1_764_260_540_000);
        assert!(needs_background_service(&state));
        state.alarms[0].snoozed_until_unix_ms = None;

        // Enabled alarm DOES require daemon.
        state.alarms[0].enabled = true;
        assert!(needs_background_service(&state));
        state.alarms[0].enabled = false;

        // Active ringing alarm DOES require daemon.
        state.ringing_alarms.push(SavedRingingAlarm {
            alarm_id: "a1".into(),
            label: "Wake".into(),
            hour: 7,
            minute: 0,
            sound_enabled: true,
            snooze_minutes: 9,
            is_snooze_followup: false,
            ringing_since_unix_ms: 1_764_260_000_000,
        });
        assert!(needs_background_service(&state));
    }

    #[test]
    fn update_state_locked_increments_revision_and_persists() {
        let dir = temp_dir("locked-update");

        let (state1, _) = update_state_locked(&dir, |s| {
            s.use_24h = false;
            (true, ())
        })
        .unwrap();
        assert_eq!(state1.revision, 1);
        assert!(!state1.use_24h);

        // No-op update should not increment revision.
        let (state2, _) = update_state_locked(&dir, |_| (false, ())).unwrap();
        assert_eq!(state2.revision, 1);

        let (state3, _) = update_state_locked(&dir, |s| {
            s.sound_enabled = false;
            (true, ())
        })
        .unwrap();
        assert_eq!(state3.revision, 2);
        assert!(!state3.sound_enabled);
        assert_eq!(load_state(&dir).revision, 2);

        let _ = fs::remove_dir_all(&dir);
    }
}
