//! Domain models for Dusky Clock: world clocks, alarms, stopwatch, timers, and alerts.

pub mod alarm;
pub mod alerts;
pub mod stopwatch;
pub mod timer;
pub mod world;

use serde::{Deserialize, Serialize};

#[derive(Debug, Clone, Copy, PartialEq, Eq, Hash, Default, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum ClockTab {
    #[default]
    World,
    Alarms,
    Stopwatch,
    Timers,
}

impl ClockTab {
    pub const ALL: [Self; 4] = [Self::World, Self::Alarms, Self::Stopwatch, Self::Timers];

    pub fn parse(raw: &str) -> Option<Self> {
        match raw.trim().to_ascii_lowercase().as_str() {
            "world" | "clocks" => Some(Self::World),
            "alarm" | "alarms" => Some(Self::Alarms),
            "stopwatch" => Some(Self::Stopwatch),
            "timer" | "timers" => Some(Self::Timers),
            _ => None,
        }
    }

    pub fn as_str(self) -> &'static str {
        match self {
            Self::World => "world",
            Self::Alarms => "alarms",
            Self::Stopwatch => "stopwatch",
            Self::Timers => "timers",
        }
    }

    pub fn label(self) -> &'static str {
        match self {
            Self::World => "World",
            Self::Alarms => "Alarms",
            Self::Stopwatch => "Stopwatch",
            Self::Timers => "Timers",
        }
    }

    pub fn icon_name(self) -> &'static str {
        match self {
            Self::World => "globe",
            Self::Alarms => "bell",
            Self::Stopwatch => "stopwatch",
            Self::Timers => "timer",
        }
    }

    pub fn shortcut_hint(self) -> &'static str {
        match self {
            Self::World => "Ctrl+1",
            Self::Alarms => "Ctrl+2",
            Self::Stopwatch => "Ctrl+3",
            Self::Timers => "Ctrl+4",
        }
    }
}

/// Format `(hour, minute)` with optional `second` into `(time_digits, meridiem)`.
pub fn format_clock_parts(
    hour: u8,
    minute: u8,
    second: Option<u8>,
    use_24h: bool,
) -> (String, Option<&'static str>) {
    let hour = hour.min(23);
    let minute = minute.min(59);
    let (display_hour, meridiem) = if use_24h {
        (hour, None)
    } else {
        let pm = hour >= 12;
        let h12 = match hour % 12 {
            0 => 12,
            h => h,
        };
        (h12, Some(if pm { "PM" } else { "AM" }))
    };

    let digits = match (use_24h, second) {
        (true, Some(sec)) => format!("{display_hour:02}:{minute:02}:{:02}", sec.min(59)),
        (true, None) => format!("{display_hour:02}:{minute:02}"),
        (false, Some(sec)) => format!("{display_hour}:{minute:02}:{:02}", sec.min(59)),
        (false, None) => format!("{display_hour}:{minute:02}"),
    };

    (digits, meridiem)
}

/// Format `(hour, minute)` with optional `second` into a single display string.
pub fn format_clock_time(hour: u8, minute: u8, second: Option<u8>, use_24h: bool) -> String {
    let (digits, meridiem) = format_clock_parts(hour, minute, second, use_24h);
    match meridiem {
        Some(m) => format!("{digits} {m}"),
        None => digits,
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn clock_tab_parses_and_round_trips() {
        for tab in ClockTab::ALL {
            assert_eq!(ClockTab::parse(tab.as_str()), Some(tab));
        }
        assert_eq!(ClockTab::parse("  ALARMS "), Some(ClockTab::Alarms));
        assert_eq!(ClockTab::parse("alarm"), Some(ClockTab::Alarms));
        assert_eq!(ClockTab::parse("timer"), Some(ClockTab::Timers));
        assert_eq!(ClockTab::parse("clocks"), Some(ClockTab::World));
        assert_eq!(ClockTab::parse("unknown"), None);
    }

    #[test]
    fn clock_time_formatting_covers_midnight_noon_and_seconds() {
        assert_eq!(format_clock_time(0, 5, None, true), "00:05");
        assert_eq!(format_clock_time(0, 5, None, false), "12:05 AM");
        assert_eq!(format_clock_time(12, 0, None, false), "12:00 PM");
        assert_eq!(format_clock_time(13, 9, Some(4), false), "1:09:04 PM");
        assert_eq!(format_clock_time(23, 59, Some(58), true), "23:59:58");
    }
}
