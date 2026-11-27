//! Monotonic high-precision stopwatch with O(1) lap delta and fastest/slowest tracking.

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
    fn duration_formatting_handles_subhour_and_multihour() {
        assert_eq!(format_lap_duration(Duration::ZERO), "00:00.00");
        assert_eq!(format_lap_duration(Duration::from_millis(65_430)), "01:05.43");
        assert_eq!(
            format_lap_duration(Duration::from_millis(3_661_090)),
            "1:01:01.09"
        );
    }
}
