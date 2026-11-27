//! Concurrent monotonic countdown timers, quick presets, active-first sorting,
//! completion notices, and wall-clock persistence across close, suspend, and reboot.

use crate::storage::{self, SavedCompletedTimerNotice, SavedTimer, SavedTimerState};
use chrono::{DateTime, Local, TimeDelta};
use std::collections::HashSet;
use std::time::{Duration, Instant};

pub const MAX_TIMER_SECS: u64 = 99 * 3600 + 59 * 60 + 59;

/// Timers that expired while the app/system was down within this window still trigger
/// a one-time notification and chime; older expirations transition silently to `Completed`.
pub const TIMER_FRESHNESS_WINDOW_MS: i64 = 15 * 60 * 1000;

pub const QUICK_PRESETS: &[(&str, u64)] = &[
    ("1m", 60),
    ("5m", 5 * 60),
    ("10m", 10 * 60),
    ("15m", 15 * 60),
    ("30m", 30 * 60),
    ("1h", 60 * 60),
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
    /// Runtime total denominator that expands smoothly when `+1m` extends remaining time past `initial_duration`.
    effective_total: Duration,
    remaining_paused: Duration,
    pub state: TimerState,
    pub sound_enabled: bool,
    completed_unix_ms: Option<i64>,
}

impl CountdownTimer {
    pub fn new(label: String, duration: Duration, sound_enabled: bool) -> Self {
        Self {
            id: uuid::Uuid::new_v4().to_string(),
            label: label.trim().to_string(),
            initial_duration: duration,
            effective_total: duration,
            remaining_paused: duration,
            state: TimerState::Idle,
            sound_enabled,
            completed_unix_ms: None,
        }
    }

    pub fn from_saved(saved: &SavedTimer) -> Option<Self> {
        let now_instant = Instant::now();
        let now_unix_ms = storage::current_unix_ms();
        Self::from_persisted(saved, now_instant, now_unix_ms).map(|(timer, _, _)| timer)
    }

    /// Hydrates a persisted timer against current monotonic and UTC wall-clock time.
    ///
    /// Returns `(timer, fresh_completion_to_alert, state_mutated)`.
    pub fn from_persisted(
        saved: &SavedTimer,
        now_instant: Instant,
        now_unix_ms: i64,
    ) -> Option<(Self, bool, bool)> {
        if saved.duration_secs == 0 || saved.duration_secs > MAX_TIMER_SECS {
            return None;
        }
        let initial_duration = Duration::from_secs(saved.duration_secs);
        let mut effective_total = Duration::from_secs(
            saved
                .effective_total_secs
                .unwrap_or(saved.duration_secs)
                .clamp(saved.duration_secs, MAX_TIMER_SECS),
        );
        let id = if saved.id.trim().is_empty() {
            uuid::Uuid::new_v4().to_string()
        } else {
            saved.id.clone()
        };
        let label = saved.label.trim().to_string();
        let max_timer_ms = MAX_TIMER_SECS.saturating_mul(1000);

        let mut fresh_completion = false;
        let mut state_mutated = false;

        let (state, remaining_paused, completed_unix_ms) = match saved.state {
            SavedTimerState::Idle => {
                effective_total = initial_duration;
                (TimerState::Idle, initial_duration, None)
            }
            SavedTimerState::Paused { remaining_ms } => {
                if remaining_ms == 0 {
                    effective_total = initial_duration;
                    state_mutated = true;
                    (TimerState::Idle, initial_duration, None)
                } else {
                    let rem = Duration::from_millis(remaining_ms.min(max_timer_ms));
                    effective_total = effective_total.max(rem);
                    (TimerState::Paused, rem, None)
                }
            }
            SavedTimerState::Running { target_unix_ms } => {
                if now_unix_ms >= target_unix_ms {
                    let overdue_ms = now_unix_ms.saturating_sub(target_unix_ms);
                    fresh_completion = overdue_ms <= TIMER_FRESHNESS_WINDOW_MS;
                    state_mutated = true;
                    (TimerState::Completed, Duration::ZERO, Some(target_unix_ms))
                } else {
                    let rem_ms = (target_unix_ms - now_unix_ms) as u64;
                    let clamped_ms = rem_ms.min(max_timer_ms);
                    if clamped_ms != rem_ms {
                        state_mutated = true;
                    }
                    let rem = Duration::from_millis(clamped_ms);
                    effective_total = effective_total.max(rem);
                    (
                        TimerState::Running {
                            deadline: now_instant + rem,
                        },
                        rem,
                        None,
                    )
                }
            }
            SavedTimerState::Completed { completed_unix_ms } => (
                TimerState::Completed,
                Duration::ZERO,
                Some(completed_unix_ms),
            ),
        };

        let timer = Self {
            id,
            label,
            initial_duration,
            effective_total,
            remaining_paused,
            state,
            sound_enabled: saved.sound_enabled,
            completed_unix_ms,
        };

        Some((timer, fresh_completion, state_mutated))
    }

    pub fn to_saved_at(&self, now_instant: Instant, now_unix_ms: i64) -> SavedTimer {
        let duration_secs = self.initial_duration.as_secs().max(1);
        let effective_secs = self.effective_total.as_secs().max(duration_secs);
        let effective_total_secs = if effective_secs > duration_secs {
            Some(effective_secs.min(MAX_TIMER_SECS))
        } else {
            None
        };

        let state = match self.state {
            TimerState::Idle => SavedTimerState::Idle,
            TimerState::Paused => SavedTimerState::Paused {
                remaining_ms: self.remaining_paused.as_millis().min(u64::MAX as u128) as u64,
            },
            TimerState::Running { deadline } => {
                let rem_ms = deadline
                    .saturating_duration_since(now_instant)
                    .as_millis()
                    .min(i64::MAX as u128) as i64;
                SavedTimerState::Running {
                    target_unix_ms: now_unix_ms.saturating_add(rem_ms),
                }
            }
            TimerState::Completed => SavedTimerState::Completed {
                completed_unix_ms: self.completed_unix_ms.unwrap_or(now_unix_ms),
            },
        };

        SavedTimer {
            id: self.id.clone(),
            label: self.label.clone(),
            duration_secs,
            effective_total_secs,
            sound_enabled: self.sound_enabled,
            state,
        }
    }

    pub fn to_saved(&self) -> SavedTimer {
        self.to_saved_at(Instant::now(), storage::current_unix_ms())
    }

    pub fn display_label(&self) -> String {
        if !self.label.is_empty() {
            self.label.clone()
        } else {
            format!(
                "{} Timer",
                format_duration_compact(self.initial_duration.as_secs())
            )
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

    /// Projected local wall-clock completion timestamp for a running timer.
    pub fn projected_end_time(
        &self,
        now_instant: Instant,
        now_local: DateTime<Local>,
    ) -> Option<DateTime<Local>> {
        if !self.is_running() {
            return None;
        }
        let rem = self.remaining_at(now_instant);
        let rem_ms = rem.as_millis().min(i64::MAX as u128) as i64;
        Some(now_local + TimeDelta::milliseconds(rem_ms))
    }

    /// Elapsed completion progress quantized to `0..=1000` for zero-allocation quad layout.
    pub fn progress_permille_at(&self, now: Instant) -> u16 {
        let total = self.effective_total.as_secs_f64();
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
                    self.effective_total = self.initial_duration;
                    self.initial_duration
                } else {
                    self.remaining_paused
                };
                self.completed_unix_ms = None;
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
                self.completed_unix_ms = Some(storage::current_unix_ms());
                self.state = TimerState::Completed;
            } else {
                self.remaining_paused = left;
                self.completed_unix_ms = None;
                self.state = TimerState::Paused;
            }
        }
    }

    /// Extends an active (running or paused) countdown by `extra`, capped at `MAX_TIMER_SECS`.
    pub fn add_time_at(&mut self, extra: Duration, now: Instant) -> bool {
        if extra.is_zero() {
            return false;
        }
        let max_dur = Duration::from_secs(MAX_TIMER_SECS);
        match self.state {
            TimerState::Running { deadline } => {
                let current_rem = deadline.saturating_duration_since(now);
                let new_rem = current_rem.saturating_add(extra).min(max_dur);
                if new_rem == current_rem {
                    return false;
                }
                self.state = TimerState::Running {
                    deadline: now + new_rem,
                };
                self.effective_total = self.effective_total.max(new_rem);
                true
            }
            TimerState::Paused => {
                let new_rem = self.remaining_paused.saturating_add(extra).min(max_dur);
                if new_rem == self.remaining_paused {
                    return false;
                }
                self.remaining_paused = new_rem;
                self.effective_total = self.effective_total.max(new_rem);
                true
            }
            TimerState::Idle | TimerState::Completed => false,
        }
    }

    pub fn reset(&mut self) {
        self.effective_total = self.initial_duration;
        self.remaining_paused = self.initial_duration;
        self.completed_unix_ms = None;
        self.state = TimerState::Idle;
    }

    pub fn restart_at(&mut self, now: Instant) {
        self.effective_total = self.initial_duration;
        self.remaining_paused = self.initial_duration;
        self.completed_unix_ms = None;
        self.state = TimerState::Running {
            deadline: now + self.initial_duration,
        };
    }

    /// Advances running state and returns `true` on the exact `Running -> Completed` edge.
    pub fn tick_at(&mut self, now: Instant, now_unix_ms: i64) -> bool {
        if let TimerState::Running { deadline } = self.state
            && now >= deadline
        {
            self.remaining_paused = Duration::ZERO;
            self.completed_unix_ms = Some(now_unix_ms);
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

impl CompletedTimerNotice {
    fn from_saved(saved: &SavedCompletedTimerNotice) -> Self {
        Self {
            timer_id: saved.timer_id.clone(),
            label: saved.label.clone(),
            initial_secs: saved.initial_secs,
            sound_enabled: saved.sound_enabled,
        }
    }

    fn to_saved(&self) -> SavedCompletedTimerNotice {
        SavedCompletedTimerNotice {
            timer_id: self.timer_id.clone(),
            label: self.label.clone(),
            initial_secs: self.initial_secs,
            sound_enabled: self.sound_enabled,
        }
    }
}

#[derive(Debug, Default)]
pub struct TimerStore {
    pub timers: Vec<CountdownTimer>,
    pub completed_notices: Vec<CompletedTimerNotice>,
}

impl TimerStore {
    pub fn from_saved(saved: &[SavedTimer]) -> Self {
        let now_instant = Instant::now();
        let now_unix_ms = storage::current_unix_ms();
        let (store, _, _) = Self::from_persisted(saved, &[], now_instant, now_unix_ms);
        store
    }

    /// Hydrates timers and completion notices from persisted wall-clock state.
    ///
    /// Returns `(store, freshly_expired_notices_to_alert, state_mutated)`.
    pub fn from_persisted(
        saved_timers: &[SavedTimer],
        saved_notices: &[SavedCompletedTimerNotice],
        now_instant: Instant,
        now_unix_ms: i64,
    ) -> (Self, Vec<CompletedTimerNotice>, bool) {
        let mut timers = Vec::with_capacity(saved_timers.len());
        let mut timer_ids = HashSet::with_capacity(saved_timers.len());
        let mut fresh_alerts = Vec::new();
        let mut state_mutated = false;

        for saved in saved_timers {
            if let Some((timer, fresh_completion, mutated)) =
                CountdownTimer::from_persisted(saved, now_instant, now_unix_ms)
            {
                state_mutated |= mutated;
                if fresh_completion {
                    fresh_alerts.push(CompletedTimerNotice {
                        timer_id: timer.id.clone(),
                        label: timer.display_label(),
                        initial_secs: timer.initial_duration.as_secs(),
                        sound_enabled: timer.sound_enabled,
                    });
                }
                timer_ids.insert(timer.id.clone());
                timers.push(timer);
            }
        }

        let mut completed_notices = Vec::new();
        let mut seen_notices = HashSet::new();
        for saved_notice in saved_notices {
            if timer_ids.contains(&saved_notice.timer_id)
                && saved_notice.initial_secs > 0
                && seen_notices.insert(saved_notice.timer_id.clone())
            {
                completed_notices.push(CompletedTimerNotice::from_saved(saved_notice));
            }
        }

        for fresh in &fresh_alerts {
            completed_notices.retain(|n| n.timer_id != fresh.timer_id);
            completed_notices.push(fresh.clone());
        }

        let store = Self {
            timers,
            completed_notices,
        };
        (store, fresh_alerts, state_mutated)
    }

    pub fn to_saved_at(&self, now_instant: Instant, now_unix_ms: i64) -> Vec<SavedTimer> {
        self.timers
            .iter()
            .map(|t| t.to_saved_at(now_instant, now_unix_ms))
            .collect()
    }

    pub fn to_saved(&self) -> Vec<SavedTimer> {
        self.to_saved_at(Instant::now(), storage::current_unix_ms())
    }

    pub fn notices_to_saved(&self) -> Vec<SavedCompletedTimerNotice> {
        self.completed_notices
            .iter()
            .map(CompletedTimerNotice::to_saved)
            .collect()
    }

    /// Returns the soonest UTC epoch-millisecond deadline across all running timers.
    pub fn next_deadline_unix_ms(&self, now_instant: Instant, now_unix_ms: i64) -> Option<i64> {
        self.timers
            .iter()
            .filter_map(|t| match t.state {
                TimerState::Running { deadline } => {
                    let rem_ms = deadline
                        .saturating_duration_since(now_instant)
                        .as_millis()
                        .min(i64::MAX as u128) as i64;
                    Some(now_unix_ms.saturating_add(rem_ms))
                }
                _ => None,
            })
            .min()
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

    pub fn add_time_at(&mut self, id: &str, extra: Duration, now: Instant) -> bool {
        let Some(timer) = self.timers.iter_mut().find(|t| t.id == id) else {
            return false;
        };
        timer.add_time_at(extra, now)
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

    pub fn tick_at(&mut self, now: Instant, now_unix_ms: i64) -> Vec<CompletedTimerNotice> {
        let mut newly_completed = Vec::new();
        for timer in &mut self.timers {
            if timer.tick_at(now, now_unix_ms) {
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

    /// Returns timer indices ordered for display: Completed first, then Running
    /// (soonest completion first), then Paused (shortest remaining first), then Idle
    /// in their stable saved order.
    pub fn sorted_indices(&self, now: Instant) -> Vec<usize> {
        let mut indices: Vec<usize> = (0..self.timers.len()).collect();
        indices.sort_by_key(|&idx| {
            let timer = &self.timers[idx];
            match timer.state {
                TimerState::Completed => (0_u8, Duration::ZERO, idx),
                TimerState::Running { .. } => (1_u8, timer.remaining_at(now), idx),
                TimerState::Paused => (2_u8, timer.remaining_at(now), idx),
                TimerState::Idle => (3_u8, Duration::ZERO, idx),
            }
        });
        indices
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
    fn quick_presets_include_extended_durations() {
        assert!(QUICK_PRESETS.contains(&("1m", 60)));
        assert!(QUICK_PRESETS.contains(&("30m", 30 * 60)));
        assert!(QUICK_PRESETS.contains(&("1h", 3600)));
    }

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
        let unix0 = 1_764_260_000_000;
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
        let completed = store.tick_at(t2, unix0 + 10_000);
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
    fn add_time_bumps_running_and_paused_timers_and_reset_restores_initial() {
        let mut store = TimerStore::default();
        let t0 = Instant::now();
        let id = store
            .add_and_start_at("Coffee".into(), Duration::from_secs(60), true, t0)
            .unwrap();

        // After 20s (40s left), adding +1m yields 100s remaining and scales effective_total to 100s.
        let t1 = t0 + Duration::from_secs(20);
        assert!(store.add_time_at(&id, Duration::from_secs(60), t1));
        let timer = store.timers.iter().find(|t| t.id == id).unwrap();
        assert_eq!(timer.remaining_at(t1), Duration::from_secs(100));
        assert_eq!(timer.initial_duration, Duration::from_secs(60));
        assert_eq!(timer.progress_permille_at(t1), 0);

        // Pause after 50s -> 50s left -> 50% of 100s effective total.
        let t2 = t1 + Duration::from_secs(50);
        assert!(store.toggle_at(&id, t2));
        let timer = store.timers.iter().find(|t| t.id == id).unwrap();
        assert_eq!(timer.progress_permille_at(t2), 500);

        // Bump while paused -> 110s remaining, bounded and valid.
        assert!(store.add_time_at(&id, Duration::from_secs(60), t2));
        let timer = store.timers.iter().find(|t| t.id == id).unwrap();
        assert_eq!(timer.remaining_at(t2), Duration::from_secs(110));
        assert!(timer.progress_permille_at(t2) <= 1000);

        // Reset restores original 60s duration; bumping an idle timer is ignored.
        assert!(store.reset(&id));
        assert!(!store.add_time_at(&id, Duration::from_secs(60), t2));
        let timer = store.timers.iter().find(|t| t.id == id).unwrap();
        assert_eq!(timer.remaining_at(t2), Duration::from_secs(60));

        // Clamping respects MAX_TIMER_SECS.
        let max_id = store
            .add_and_start_at(
                "Long".into(),
                Duration::from_secs(MAX_TIMER_SECS - 10),
                true,
                t2,
            )
            .unwrap();
        assert!(store.add_time_at(&max_id, Duration::from_secs(60), t2));
        let max_timer = store.timers.iter().find(|t| t.id == max_id).unwrap();
        assert_eq!(
            max_timer.remaining_at(t2),
            Duration::from_secs(MAX_TIMER_SECS)
        );
        assert!(!store.add_time_at(&max_id, Duration::from_secs(60), t2));
    }

    #[test]
    fn reboot_hydration_respects_running_paused_and_15m_freshness_window() {
        let base_unix_ms = 1_764_260_000_000;
        let saved_timers = vec![
            // Still running: 5 minutes left after reboot.
            SavedTimer {
                id: "still-running".into(),
                label: "Roast".into(),
                duration_secs: 600,
                effective_total_secs: Some(660),
                sound_enabled: true,
                state: SavedTimerState::Running {
                    target_unix_ms: base_unix_ms + 300_000,
                },
            },
            // Paused: 90s remaining.
            SavedTimer {
                id: "paused".into(),
                label: "Steep".into(),
                duration_secs: 180,
                effective_total_secs: None,
                sound_enabled: true,
                state: SavedTimerState::Paused {
                    remaining_ms: 90_000,
                },
            },
            // Expired 10 minutes ago (<= 15m): transitions to Completed AND alerts once.
            SavedTimer {
                id: "fresh-expired".into(),
                label: "Tea".into(),
                duration_secs: 240,
                effective_total_secs: None,
                sound_enabled: true,
                state: SavedTimerState::Running {
                    target_unix_ms: base_unix_ms - 10 * 60 * 1000,
                },
            },
            // Expired 20 minutes ago (> 15m): transitions silently to Completed without alerting.
            SavedTimer {
                id: "stale-expired".into(),
                label: "Laundry".into(),
                duration_secs: 1800,
                effective_total_secs: None,
                sound_enabled: true,
                state: SavedTimerState::Running {
                    target_unix_ms: base_unix_ms - 20 * 60 * 1000,
                },
            },
        ];

        let boot_instant = Instant::now();
        let (store, alerts, mutated) =
            TimerStore::from_persisted(&saved_timers, &[], boot_instant, base_unix_ms);

        assert!(mutated);
        assert_eq!(alerts.len(), 1);
        assert_eq!(alerts[0].timer_id, "fresh-expired");
        assert_eq!(store.completed_notices.len(), 1);
        assert_eq!(store.completed_notices[0].timer_id, "fresh-expired");

        let running = store
            .timers
            .iter()
            .find(|t| t.id == "still-running")
            .unwrap();
        assert!(running.is_running());
        assert_eq!(running.remaining_at(boot_instant), Duration::from_secs(300));
        assert_eq!(
            store.next_deadline_unix_ms(boot_instant, base_unix_ms),
            Some(base_unix_ms + 300_000)
        );

        let paused = store.timers.iter().find(|t| t.id == "paused").unwrap();
        assert!(paused.is_paused());
        assert_eq!(paused.remaining_at(boot_instant), Duration::from_secs(90));

        let fresh = store
            .timers
            .iter()
            .find(|t| t.id == "fresh-expired")
            .unwrap();
        assert!(fresh.is_completed());

        let stale = store
            .timers
            .iter()
            .find(|t| t.id == "stale-expired")
            .unwrap();
        assert!(stale.is_completed());

        // Round-trip save preserves effective_total_secs and running deadline.
        let resaved = store.to_saved_at(boot_instant, base_unix_ms);
        let saved_running = resaved.iter().find(|t| t.id == "still-running").unwrap();
        assert_eq!(saved_running.effective_total_secs, Some(660));
        assert_eq!(
            saved_running.state,
            SavedTimerState::Running {
                target_unix_ms: base_unix_ms + 300_000
            }
        );
    }

    #[test]
    fn sorted_indices_orders_completed_then_running_then_paused_then_idle() {
        let t0 = Instant::now();
        let unix0 = 1_764_260_000_000;
        let mut store = TimerStore::from_saved(&[
            SavedTimer {
                id: "idle-a".into(),
                label: "Idle A".into(),
                duration_secs: 600,
                effective_total_secs: None,
                sound_enabled: true,
                state: SavedTimerState::Idle,
            },
            SavedTimer {
                id: "idle-b".into(),
                label: "Idle B".into(),
                duration_secs: 120,
                effective_total_secs: None,
                sound_enabled: true,
                state: SavedTimerState::Idle,
            },
        ]);

        let run_long = store
            .add_and_start_at("Run Long".into(), Duration::from_secs(300), true, t0)
            .unwrap();
        let paused_short = store
            .add_and_start_at("Paused Short".into(), Duration::from_secs(45), true, t0)
            .unwrap();
        let run_short = store
            .add_and_start_at("Run Short".into(), Duration::from_secs(90), true, t0)
            .unwrap();
        let done_id = store
            .add_and_start_at("Done".into(), Duration::from_secs(5), true, t0)
            .unwrap();

        let t1 = t0 + Duration::from_secs(5);
        store.toggle_at(&paused_short, t1);
        store.tick_at(t1, unix0 + 5_000);

        let ordered_ids: Vec<&str> = store
            .sorted_indices(t1)
            .into_iter()
            .map(|i| store.timers[i].id.as_str())
            .collect();

        assert_eq!(
            ordered_ids,
            vec![
                done_id.as_str(),
                run_short.as_str(),
                run_long.as_str(),
                paused_short.as_str(),
                "idle-a",
                "idle-b",
            ]
        );
    }

    #[test]
    fn countdown_formatting_ceils_subseconds_when_running() {
        assert_eq!(format_countdown(Duration::from_millis(500), true), "00:01");
        assert_eq!(format_countdown(Duration::ZERO, true), "00:00");
        assert_eq!(
            format_countdown(Duration::from_secs(3665), false),
            "01:01:05"
        );
        assert_eq!(format_duration_compact(3660), "1h 1m");
        assert_eq!(format_duration_compact(45), "45s");
    }
}
