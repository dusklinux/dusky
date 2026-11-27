//! Monotonic high-precision stopwatch with O(1) lap delta, fastest/slowest tracking,
//! and wall-clock persistence across window close, suspend, and system reboot.

use crate::storage::{SavedLap, SavedStopwatch};
use std::time::{Duration, Instant};

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct LapEntry {
    pub number: usize,
    pub lap_duration: Duration,
    pub total_duration: Duration,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
enum StopwatchState {
    Idle,
    Running {
        started_at: Instant,
        accumulated: Duration,
    },
    Paused {
        accumulated: Duration,
    },
}

#[derive(Debug, Clone)]
pub struct Stopwatch {
    state: StopwatchState,
    laps: Vec<LapEntry>,
    last_lap_total: Duration,
    fastest_index: Option<usize>,
    slowest_index: Option<usize>,
}

impl Default for Stopwatch {
    fn default() -> Self {
        Self::new()
    }
}

impl Stopwatch {
    pub fn new() -> Self {
        Self {
            state: StopwatchState::Idle,
            laps: Vec::new(),
            last_lap_total: Duration::ZERO,
            fastest_index: None,
            slowest_index: None,
        }
    }

    /// Reconstructs stopwatch state across close, suspend, or reboot using UTC wall-clock deltas.
    pub fn from_saved(saved: &SavedStopwatch, now_instant: Instant, now_unix_ms: i64) -> Self {
        let mut sw = Self::new();

        let mut prev_total_ms = 0u64;
        for lap in &saved.laps {
            if lap.total_duration_ms < prev_total_ms {
                continue;
            }
            let lap_ms = lap.total_duration_ms.saturating_sub(prev_total_ms);
            prev_total_ms = lap.total_duration_ms;

            let idx = sw.laps.len();
            let lap_duration = Duration::from_millis(lap_ms);
            let total_duration = Duration::from_millis(lap.total_duration_ms);
            sw.laps.push(LapEntry {
                number: idx + 1,
                lap_duration,
                total_duration,
            });
            sw.last_lap_total = total_duration;

            match sw.fastest_index {
                None => sw.fastest_index = Some(idx),
                Some(best) if lap_duration < sw.laps[best].lap_duration => {
                    sw.fastest_index = Some(idx);
                }
                _ => {}
            }

            match sw.slowest_index {
                None => sw.slowest_index = Some(idx),
                Some(worst) if lap_duration > sw.laps[worst].lap_duration => {
                    sw.slowest_index = Some(idx);
                }
                _ => {}
            }
        }

        if let Some(started_unix_ms) = saved.started_unix_ms {
            let delta_ms = now_unix_ms.saturating_sub(started_unix_ms).max(0) as u64;
            let total_accumulated =
                Duration::from_millis(saved.accumulated_ms.saturating_add(delta_ms))
                    .max(sw.last_lap_total);
            sw.state = StopwatchState::Running {
                started_at: now_instant,
                accumulated: total_accumulated,
            };
        } else if saved.accumulated_ms > 0 || !sw.laps.is_empty() {
            let accumulated = Duration::from_millis(saved.accumulated_ms).max(sw.last_lap_total);
            sw.state = StopwatchState::Paused { accumulated };
        }

        sw
    }

    /// Snapshots the stopwatch into a reboot-safe wall-clock representation.
    pub fn to_saved_at(&self, now_instant: Instant, now_unix_ms: i64) -> SavedStopwatch {
        let laps: Vec<SavedLap> = self
            .laps
            .iter()
            .map(|lap| SavedLap {
                number: lap.number,
                lap_duration_ms: lap.lap_duration.as_millis().min(u64::MAX as u128) as u64,
                total_duration_ms: lap.total_duration.as_millis().min(u64::MAX as u128) as u64,
            })
            .collect();

        match self.state {
            StopwatchState::Idle => SavedStopwatch::default(),
            StopwatchState::Paused { accumulated } => SavedStopwatch {
                accumulated_ms: accumulated.as_millis().min(u64::MAX as u128) as u64,
                started_unix_ms: None,
                laps,
            },
            StopwatchState::Running { .. } => {
                let elapsed = self.elapsed_at(now_instant);
                SavedStopwatch {
                    accumulated_ms: elapsed.as_millis().min(u64::MAX as u128) as u64,
                    started_unix_ms: Some(now_unix_ms),
                    laps,
                }
            }
        }
    }

    pub fn is_idle(&self) -> bool {
        matches!(self.state, StopwatchState::Idle)
    }

    pub fn is_running(&self) -> bool {
        matches!(self.state, StopwatchState::Running { .. })
    }

    pub fn is_paused(&self) -> bool {
        matches!(self.state, StopwatchState::Paused { .. })
    }

    pub fn elapsed_at(&self, now: Instant) -> Duration {
        match self.state {
            StopwatchState::Idle => Duration::ZERO,
            StopwatchState::Paused { accumulated } => accumulated,
            StopwatchState::Running {
                started_at,
                accumulated,
            } => accumulated.saturating_add(now.saturating_duration_since(started_at)),
        }
    }

    pub fn current_lap_elapsed_at(&self, now: Instant) -> Duration {
        self.elapsed_at(now).saturating_sub(self.last_lap_total)
    }

    pub fn start_at(&mut self, now: Instant) {
        match self.state {
            StopwatchState::Idle => {
                self.state = StopwatchState::Running {
                    started_at: now,
                    accumulated: Duration::ZERO,
                };
            }
            StopwatchState::Paused { accumulated } => {
                self.state = StopwatchState::Running {
                    started_at: now,
                    accumulated,
                };
            }
            StopwatchState::Running { .. } => {}
        }
    }

    pub fn pause_at(&mut self, now: Instant) {
        if let StopwatchState::Running {
            started_at,
            accumulated,
        } = self.state
        {
            self.state = StopwatchState::Paused {
                accumulated: accumulated.saturating_add(now.saturating_duration_since(started_at)),
            };
        }
    }

    pub fn toggle_at(&mut self, now: Instant) {
        if self.is_running() {
            self.pause_at(now);
        } else {
            self.start_at(now);
        }
    }

    pub fn lap_at(&mut self, now: Instant) -> Option<&LapEntry> {
        if !self.is_running() {
            return None;
        }
        let total = self.elapsed_at(now);
        let lap_duration = total.saturating_sub(self.last_lap_total);
        self.last_lap_total = total;

        let idx = self.laps.len();
        self.laps.push(LapEntry {
            number: idx + 1,
            lap_duration,
            total_duration: total,
        });

        match self.fastest_index {
            None => self.fastest_index = Some(idx),
            Some(best) if lap_duration < self.laps[best].lap_duration => {
                self.fastest_index = Some(idx);
            }
            _ => {}
        }

        match self.slowest_index {
            None => self.slowest_index = Some(idx),
            Some(worst) if lap_duration > self.laps[worst].lap_duration => {
                self.slowest_index = Some(idx);
            }
            _ => {}
        }

        self.laps.last()
    }

    pub fn reset(&mut self) {
        self.state = StopwatchState::Idle;
        self.laps.clear();
        self.last_lap_total = Duration::ZERO;
        self.fastest_index = None;
        self.slowest_index = None;
    }

    pub fn laps(&self) -> &[LapEntry] {
        &self.laps
    }

    /// Returns `(fastest_index, slowest_index)` only when there are at least 2 laps
    /// with distinct lap durations.
    pub fn fastest_and_slowest(&self) -> (Option<usize>, Option<usize>) {
        if self.laps.len() < 2 {
            return (None, None);
        }
        let (Some(fast), Some(slow)) = (self.fastest_index, self.slowest_index) else {
            return (None, None);
        };
        if self.laps[fast].lap_duration == self.laps[slow].lap_duration {
            return (None, None);
        }
        (Some(fast), Some(slow))
    }
}

/// Split elapsed duration into `(main_hms_or_ms, centiseconds)` for tabular monospace display.
pub fn format_stopwatch_parts(duration: Duration) -> (String, String) {
    let total_cs = (duration.as_millis() / 10) as u64;
    let cs = total_cs % 100;
    let total_secs = total_cs / 100;
    let secs = total_secs % 60;
    let total_mins = total_secs / 60;
    let mins = total_mins % 60;
    let hours = total_mins / 60;

    let main = if hours > 0 {
        format!("{hours}:{mins:02}:{secs:02}")
    } else {
        format!("{mins:02}:{secs:02}")
    };
    (main, format!(".{cs:02}"))
}

pub fn format_lap_duration(duration: Duration) -> String {
    let (main, cs) = format_stopwatch_parts(duration);
    format!("{main}{cs}")
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn monotonic_start_pause_resume_and_reset() {
        let mut sw = Stopwatch::new();
        let t0 = Instant::now();
        assert!(sw.is_idle());
        assert_eq!(sw.elapsed_at(t0), Duration::ZERO);

        sw.start_at(t0);
        assert!(sw.is_running());
        let t1 = t0 + Duration::from_millis(1_250);
        assert_eq!(sw.elapsed_at(t1), Duration::from_millis(1_250));

        sw.pause_at(t1);
        assert!(sw.is_paused());
        let t2 = t1 + Duration::from_secs(5);
        assert_eq!(sw.elapsed_at(t2), Duration::from_millis(1_250));

        sw.start_at(t2);
        let t3 = t2 + Duration::from_millis(750);
        assert_eq!(sw.elapsed_at(t3), Duration::from_millis(2_000));

        sw.reset();
        assert!(sw.is_idle());
        assert_eq!(sw.elapsed_at(t3), Duration::ZERO);
        assert!(sw.laps().is_empty());
    }

    #[test]
    fn laps_track_deltas_and_fastest_slowest_highlights() {
        let mut sw = Stopwatch::new();
        let t0 = Instant::now();
        assert!(sw.lap_at(t0).is_none());

        sw.start_at(t0);
        sw.lap_at(t0 + Duration::from_millis(2_000)).unwrap();
        assert_eq!(sw.fastest_and_slowest(), (None, None));

        sw.lap_at(t0 + Duration::from_millis(4_000)).unwrap();
        // Equal durations must not falsely mark fastest/slowest.
        assert_eq!(sw.fastest_and_slowest(), (None, None));

        sw.lap_at(t0 + Duration::from_millis(5_100)).unwrap(); // 1.1s (fastest, index 2)
        sw.lap_at(t0 + Duration::from_millis(8_600)).unwrap(); // 3.5s (slowest, index 3)

        assert_eq!(sw.laps().len(), 4);
        assert_eq!(sw.laps()[2].lap_duration, Duration::from_millis(1_100));
        assert_eq!(sw.laps()[3].lap_duration, Duration::from_millis(3_500));
        assert_eq!(sw.laps()[3].total_duration, Duration::from_millis(8_600));
        assert_eq!(sw.fastest_and_slowest(), (Some(2), Some(3)));
    }

    #[test]
    fn persistence_survives_reboot_suspend_and_backward_clock_steps() {
        let mut sw = Stopwatch::new();
        let t0 = Instant::now();
        sw.start_at(t0);
        sw.lap_at(t0 + Duration::from_millis(2_000)).unwrap(); // lap 1: 2.0s
        sw.lap_at(t0 + Duration::from_millis(3_200)).unwrap(); // lap 2: 1.2s (fastest)
        sw.lap_at(t0 + Duration::from_millis(6_700)).unwrap(); // lap 3: 3.5s (slowest)

        // Save while running at 8.0s elapsed.
        let save_unix_ms = 1_764_260_000_000;
        let saved_running = sw.to_saved_at(t0 + Duration::from_millis(8_000), save_unix_ms);
        assert_eq!(saved_running.accumulated_ms, 8_000);
        assert_eq!(saved_running.started_unix_ms, Some(save_unix_ms));
        assert_eq!(saved_running.laps.len(), 3);

        // Simulate reboot 45 seconds later with a brand-new monotonic Instant.
        let after_reboot = Instant::now();
        let restored = Stopwatch::from_saved(&saved_running, after_reboot, save_unix_ms + 45_000);
        assert!(restored.is_running());
        assert_eq!(
            restored.elapsed_at(after_reboot),
            Duration::from_millis(53_000)
        );
        assert_eq!(
            restored.current_lap_elapsed_at(after_reboot),
            Duration::from_millis(46_300)
        );
        assert_eq!(restored.fastest_and_slowest(), (Some(1), Some(2)));

        // Backward NTP clock step must clamp delta to zero without panicking or losing progress.
        let backward = Stopwatch::from_saved(&saved_running, after_reboot, save_unix_ms - 10_000);
        assert!(backward.is_running());
        assert_eq!(
            backward.elapsed_at(after_reboot),
            Duration::from_millis(8_000)
        );

        // Paused stopwatch does not advance across reboot.
        sw.pause_at(t0 + Duration::from_millis(8_000));
        let saved_paused = sw.to_saved_at(t0 + Duration::from_millis(8_000), save_unix_ms);
        assert_eq!(saved_paused.started_unix_ms, None);
        let restored_paused =
            Stopwatch::from_saved(&saved_paused, after_reboot, save_unix_ms + 300_000);
        assert!(restored_paused.is_paused());
        assert_eq!(
            restored_paused.elapsed_at(after_reboot),
            Duration::from_millis(8_000)
        );
        assert_eq!(restored_paused.fastest_and_slowest(), (Some(1), Some(2)));
    }

    #[test]
    fn duration_formatting_handles_subhour_and_multihour() {
        assert_eq!(format_lap_duration(Duration::ZERO), "00:00.00");
        assert_eq!(
            format_lap_duration(Duration::from_millis(65_430)),
            "01:05.43"
        );
        assert_eq!(
            format_lap_duration(Duration::from_millis(3_661_090)),
            "1:01:01.09"
        );
    }
}
