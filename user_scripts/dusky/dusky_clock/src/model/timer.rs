//! Concurrent monotonic countdown timers, quick presets, and completion notices.

use crate::storage::SavedTimer;
use std::time::{Duration, Instant};

pub const MAX_TIMER_SECS: u64 = 99 * 3600 + 59 * 60 + 59;

pub const QUICK_PRESETS: &[(&str, u64)] = &[
    ("1m", 60),
    ("5m", 5 * 60),
    ("10m", 10 * 60),
    ("15m", 15 * 60),
];

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum TimerState {
    Idle,
    Running { deadline: Instant },
    Paused,
    Completed,
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct CountdownTimer {
    pub id: String,
    pub label: String,
    pub initial_duration: Duration,
    remaining_paused: Duration,
    pub state: TimerState,
    pub sound_enabled: bool,
}

impl CountdownTimer {
    pub fn new(label: String, duration: Duration, sound_enabled: bool) -> Self {
        Self {
            id: uuid::Uuid::new_v4().to_string(),
            label: label.trim().to_string(),
            initial_duration: duration,
            remaining_paused: duration,
            state: TimerState::Idle,
            sound_enabled,
        }
    }

    pub fn from_saved(saved: &SavedTimer) -> Option<Self> {
        if saved.duration_secs == 0 || saved.duration_secs > MAX_TIMER_SECS {
            return None;
        }
        let duration = Duration::from_secs(saved.duration_secs);
        Some(Self {
            id: if saved.id.trim().is_empty() {
                uuid::Uuid::new_v4().to_string()
            } else {
                saved.id.clone()
            },
            label: saved.label.trim().to_string(),
            initial_duration: duration,
            remaining_paused: duration,
            state: TimerState::Idle,
            sound_enabled: saved.sound_enabled,
        })
    }

    pub fn to_saved(&self) -> SavedTimer {
        SavedTimer {
            id: self.id.clone(),
            label: self.label.clone(),
            duration_secs: self.initial_duration.as_secs().max(1),
            sound_enabled: self.sound_enabled,
        }
    }

    pub fn display_label(&self) -> String {
        if !self.label.is_empty() {
            self.label.clone()
        } else {
            format!("{} Timer", format_duration_compact(self.initial_duration.as_secs()))
        }
    }

    pub fn is_running(&self) -> bool {
        matches!(self.state, TimerState::Running { .. })
    }

    pub fn is_paused(&self) -> bool {
        matches!(self.state, TimerState::Paused)
    }

    pub fn is_completed(&self) -> bool {
        matches!(self.state, TimerState::Completed)
    }

    pub fn remaining_at(&self, now: Instant) -> Duration {
        match self.state {
            TimerState::Idle | TimerState::Paused => self.remaining_paused,
            TimerState::Running { deadline } => deadline.saturating_duration_since(now),
            TimerState::Completed => Duration::ZERO,
        }
    }

    /// Elapsed completion progress quantized to `0..=1000` for zero-allocation quad layout.
    pub fn progress_permille_at(&self, now: Instant) -> u16 {
        let total = self.initial_duration.as_secs_f64();
        if total <= 0.0 {
            return 1000;
        }
        let remaining = self.remaining_at(now).as_secs_f64();
        let fraction = (1.0 - (remaining / total)).clamp(0.0, 1.0);
        (fraction * 1000.0).round() as u16
    }

    pub fn start_or_resume_at(&mut self, now: Instant) {
        match self.state {
            TimerState::Idle | TimerState::Paused => {
                let dur = if self.remaining_paused.is_zero() {
                    self.initial_duration
                } else {
                    self.remaining_paused
                };
                self.state = TimerState::Running {
                    deadline: now + dur,
                };
            }
            TimerState::Completed => {
                self.restart_at(now);
            }
            TimerState::Running { .. } => {}
        }
    }

    pub fn pause_at(&mut self, now: Instant) {
        if let TimerState::Running { deadline } = self.state {
            let left = deadline.saturating_duration_since(now);
            if left.is_zero() {
                self.remaining_paused = Duration::ZERO;
                self.state = TimerState::Completed;
            } else {
                self.remaining_paused = left;
                self.state = TimerState::Paused;
            }
        }
    }

    pub fn reset(&mut self) {
        self.remaining_paused = self.initial_duration;
        self.state = TimerState::Idle;
    }

    pub fn restart_at(&mut self, now: Instant) {
        self.remaining_paused = self.initial_duration;
        self.state = TimerState::Running {
            deadline: now + self.initial_duration,
        };
    }

    /// Advances running state and returns `true` on the exact `Running -> Completed` edge.
    pub fn tick_at(&mut self, now: Instant) -> bool {
        if let TimerState::Running { deadline } = self.state
            && now >= deadline
        {
            self.remaining_paused = Duration::ZERO;
            self.state = TimerState::Completed;
            return true;
        }
        false
    }
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct CompletedTimerNotice {
    pub timer_id: String,
    pub label: String,
    pub initial_secs: u64,
    pub sound_enabled: bool,
}

#[derive(Debug, Default)]
pub struct TimerStore {
    pub timers: Vec<CountdownTimer>,
    pub completed_notices: Vec<CompletedTimerNotice>,
}

impl TimerStore {
    pub fn from_saved(saved: &[SavedTimer]) -> Self {
        Self {
            timers: saved.iter().filter_map(CountdownTimer::from_saved).collect(),
            completed_notices: Vec::new(),
        }
    }

    pub fn to_saved(&self) -> Vec<SavedTimer> {
        self.timers.iter().map(CountdownTimer::to_saved).collect()
    }

    pub fn add_and_start_at(
        &mut self,
        label: String,
        duration: Duration,
        sound_enabled: bool,
        now: Instant,
    ) -> Option<String> {
        let secs = duration.as_secs();
        if secs == 0 || secs > MAX_TIMER_SECS {
            return None;
        }
        let mut timer = CountdownTimer::new(label, Duration::from_secs(secs), sound_enabled);
        timer.restart_at(now);
        let id = timer.id.clone();
        self.timers.insert(0, timer);
        Some(id)
    }

    pub fn toggle_at(&mut self, id: &str, now: Instant) -> bool {
        let Some(timer) = self.timers.iter_mut().find(|t| t.id == id) else {
            return false;
        };
        if timer.is_running() {
            timer.pause_at(now);
        } else {
            self.completed_notices.retain(|n| n.timer_id != id);
            timer.start_or_resume_at(now);
        }
        true
    }

    pub fn reset(&mut self, id: &str) -> bool {
        let Some(timer) = self.timers.iter_mut().find(|t| t.id == id) else {
            return false;
        };
        timer.reset();
        self.completed_notices.retain(|n| n.timer_id != id);
        true
    }

    pub fn restart_at(&mut self, id: &str, now: Instant) -> bool {
        let Some(timer) = self.timers.iter_mut().find(|t| t.id == id) else {
            return false;
        };
        timer.restart_at(now);
        self.completed_notices.retain(|n| n.timer_id != id);
        true
    }

    pub fn toggle_sound(&mut self, id: &str) -> bool {
        let Some(timer) = self.timers.iter_mut().find(|t| t.id == id) else {
            return false;
        };
        timer.sound_enabled = !timer.sound_enabled;
        true
    }

    pub fn remove(&mut self, id: &str) -> bool {
        let before = self.timers.len();
        self.timers.retain(|t| t.id != id);
        self.completed_notices.retain(|n| n.timer_id != id);
        self.timers.len() != before
    }

    pub fn dismiss_notice(&mut self, timer_id: &str) -> bool {
        let before = self.completed_notices.len();
        self.completed_notices.retain(|n| n.timer_id != timer_id);
        self.completed_notices.len() != before
    }

    pub fn dismiss_all_notices(&mut self) -> bool {
        if self.completed_notices.is_empty() {
            false
        } else {
            self.completed_notices.clear();
            true
        }
    }

    pub fn tick_at(&mut self, now: Instant) -> Vec<CompletedTimerNotice> {
        let mut newly_completed = Vec::new();
        for timer in &mut self.timers {
            if timer.tick_at(now) {
                let notice = CompletedTimerNotice {
                    timer_id: timer.id.clone(),
                    label: timer.display_label(),
                    initial_secs: timer.initial_duration.as_secs(),
                    sound_enabled: timer.sound_enabled,
                };
                self.completed_notices.retain(|n| n.timer_id != timer.id);
                self.completed_notices.push(notice.clone());
                newly_completed.push(notice);
            }
        }
        newly_completed
    }

    pub fn any_running(&self) -> bool {
        self.timers.iter().any(CountdownTimer::is_running)
    }

    pub fn running_count(&self) -> usize {
        self.timers.iter().filter(|t| t.is_running()).count()
    }
}

pub fn parse_hms_fields(hours: &str, minutes: &str, seconds: &str) -> Result<Duration, String> {
    let parse_part = |raw: &str, name: &str| -> Result<u64, String> {
        let trimmed = raw.trim();
        if trimmed.is_empty() {
            return Ok(0);
        }
        trimmed
            .parse::<u64>()
            .map_err(|_| format!("Invalid {name} value"))
    };

    let h = parse_part(hours, "hours")?;
    let m = parse_part(minutes, "minutes")?;
    let s = parse_part(seconds, "seconds")?;

    let total_secs = h
        .saturating_mul(3600)
        .saturating_add(m.saturating_mul(60))
        .saturating_add(s);

    if total_secs == 0 {
        return Err("Enter a duration greater than 0 seconds".to_string());
    }
    if total_secs > MAX_TIMER_SECS {
        return Err("Maximum timer duration is 99:59:59".to_string());
    }
    Ok(Duration::from_secs(total_secs))
}

/// Formats remaining countdown duration using ceiling seconds while active so the
/// readout stays at `00:01` until the exact completion instant (`00:00`).
pub fn format_countdown(duration: Duration, ceil_subsec: bool) -> String {
    let mut total_secs = duration.as_secs();
    if ceil_subsec && duration.subsec_nanos() > 0 {
        total_secs = total_secs.saturating_add(1);
    }
    let hours = total_secs / 3600;
    let mins = (total_secs % 3600) / 60;
    let secs = total_secs % 60;
    if hours > 0 {
        format!("{hours:02}:{mins:02}:{secs:02}")
    } else {
        format!("{mins:02}:{secs:02}")
    }
}

pub fn format_duration_compact(total_secs: u64) -> String {
    let hours = total_secs / 3600;
    let mins = (total_secs % 3600) / 60;
    let secs = total_secs % 60;
    let mut parts = Vec::with_capacity(3);
    if hours > 0 {
        parts.push(format!("{hours}h"));
    }
    if mins > 0 {
        parts.push(format!("{mins}m"));
    }
    if secs > 0 || parts.is_empty() {
        parts.push(format!("{secs}s"));
    }
    parts.join(" ")
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn parse_hms_fields_validates_bounds_and_overflow() {
        assert_eq!(
            parse_hms_fields("", "5", "").unwrap(),
            Duration::from_secs(300)
        );
        assert_eq!(
            parse_hms_fields("1", "30", "15").unwrap(),
            Duration::from_secs(5415)
        );
        assert_eq!(
            parse_hms_fields("0", "0", "90").unwrap(),
            Duration::from_secs(90)
        );
        assert!(parse_hms_fields("0", "0", "0").is_err());
        assert!(parse_hms_fields("100", "0", "0").is_err());
        assert!(parse_hms_fields("ab", "0", "0").is_err());
    }

    #[test]
    fn concurrent_timers_pause_resume_progress_and_complete() {
        let mut store = TimerStore::default();
        let t0 = Instant::now();
        let id_short = store
            .add_and_start_at("Tea".into(), Duration::from_secs(10), true, t0)
            .unwrap();
        let id_long = store
            .add_and_start_at("Pasta".into(), Duration::from_secs(60), false, t0)
            .unwrap();
        assert_eq!(store.running_count(), 2);

        // Pause the long timer halfway through the short timer.
        let t1 = t0 + Duration::from_secs(5);
        store.toggle_at(&id_long, t1);
        assert_eq!(store.running_count(), 1);
        let short = store.timers.iter().find(|t| t.id == id_short).unwrap();
        assert_eq!(short.progress_permille_at(t1), 500);

        // Complete the short timer.
        let t2 = t0 + Duration::from_secs(10);
        let completed = store.tick_at(t2);
        assert_eq!(completed.len(), 1);
        assert_eq!(completed[0].timer_id, id_short);
        assert_eq!(store.completed_notices.len(), 1);
        assert!(!store.any_running());

        let short_done = store.timers.iter().find(|t| t.id == id_short).unwrap();
        assert!(short_done.is_completed());
        assert_eq!(short_done.progress_permille_at(t2), 1000);

        // Restarting clears completion notice and resumes countdown.
        assert!(store.restart_at(&id_short, t2));
        assert!(store.completed_notices.is_empty());
        assert!(store.any_running());
    }

    #[test]
    fn countdown_formatting_ceils_subseconds_when_running() {
        assert_eq!(
            format_countdown(Duration::from_millis(500), true),
            "00:01"
        );
        assert_eq!(format_countdown(Duration::ZERO, true), "00:00");
        assert_eq!(
            format_countdown(Duration::from_secs(3665), false),
            "01:01:05"
        );
        assert_eq!(format_duration_compact(3660), "1h 1m");
        assert_eq!(format_duration_compact(45), "45s");
    }
}
