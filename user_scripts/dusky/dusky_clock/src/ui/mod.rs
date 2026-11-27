//! Iced 0.14 UI layer for Dusky Clock.

pub mod alarms;
pub mod app;
pub mod header;
pub mod overlays;
pub mod stopwatch;
pub mod style;
pub mod timers;
pub mod world;

use crate::IpcCommand;
use crate::model::ClockTab;
use crate::model::alarm::Alarm;
use crate::storage::DEFAULT_SNOOZE_MINUTES;
use chrono::{DateTime, Local, TimeDelta, Timelike};
use std::time::Instant;

pub type Element<'a, Message> =
    iced_core::Element<'a, Message, iced_core::Theme, crate::renderer::Renderer>;

pub const COMPACT_WIDTH: f32 = 580.0;
pub const NARROW_WIDTH: f32 = 480.0;

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum ToastKind {
    Info,
    Success,
    Warning,
    Error,
}

#[derive(Debug, Clone)]
pub struct Toast {
    pub kind: ToastKind,
    pub message: String,
    pub expires_at: Instant,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum Shortcut {
    Tab(ClockTab),
    New,
    Quit,
    Escape,
    Space,
    Lap,
    Reset,
}

#[derive(Debug, Clone)]
pub struct AlarmEditorState {
    pub editing_id: Option<String>,
    pub label: String,
    pub hour: u8,
    pub minute: u8,
    pub hour_input: String,
    pub minute_input: String,
    pub is_pm: bool,
    pub days: [bool; 7],
    pub sound_enabled: bool,
    pub snooze_minutes: u16,
    pub error: Option<String>,
}

impl AlarmEditorState {
    pub fn new_default(now: DateTime<Local>, use_24h: bool, default_sound: bool) -> Self {
        let suggested = now + TimeDelta::minutes(5);
        let hour = suggested.hour() as u8;
        let minute = suggested.minute() as u8;
        let mut editor = Self {
            editing_id: None,
            label: String::new(),
            hour,
            minute,
            hour_input: String::new(),
            minute_input: String::new(),
            is_pm: hour >= 12,
            days: [false; 7],
            sound_enabled: default_sound,
            snooze_minutes: DEFAULT_SNOOZE_MINUTES,
            error: None,
        };
        editor.sync_time_inputs(use_24h);
        editor
    }

    pub fn from_alarm(alarm: &Alarm, use_24h: bool) -> Self {
        let mut editor = Self {
            editing_id: Some(alarm.id.clone()),
            label: alarm.label.clone(),
            hour: alarm.hour,
            minute: alarm.minute,
            hour_input: String::new(),
            minute_input: String::new(),
            is_pm: alarm.hour >= 12,
            days: alarm.days,
            sound_enabled: alarm.sound_enabled,
            snooze_minutes: alarm.snooze_minutes.clamp(1, 120),
            error: None,
        };
        editor.sync_time_inputs(use_24h);
        editor
    }

    pub fn sync_time_inputs(&mut self, use_24h: bool) {
        self.is_pm = self.hour >= 12;
        if use_24h {
            self.hour_input = format!("{:02}", self.hour);
        } else {
            let h12 = match self.hour % 12 {
                0 => 12,
                h => h,
            };
            self.hour_input = format!("{h12:02}");
        }
        self.minute_input = format!("{:02}", self.minute);
    }

    pub fn step_hour(&mut self, delta: i8, use_24h: bool) {
        let next = (self.hour as i16 + delta as i16).rem_euclid(24) as u8;
        self.hour = next;
        self.error = None;
        self.sync_time_inputs(use_24h);
    }

    pub fn step_minute(&mut self, delta: i8, use_24h: bool) {
        let total = self.hour as i16 * 60 + self.minute as i16 + delta as i16;
        let wrapped = total.rem_euclid(24 * 60);
        self.hour = (wrapped / 60) as u8;
        self.minute = (wrapped % 60) as u8;
        self.error = None;
        self.sync_time_inputs(use_24h);
    }

    pub fn set_hour_input(&mut self, raw: String, use_24h: bool) {
        let filtered = sanitize_digits(&raw, 2);
        if let Ok(parsed) = filtered.parse::<u8>() {
            if use_24h && parsed <= 23 {
                self.hour = parsed;
                self.is_pm = parsed >= 12;
                self.error = None;
            } else if !use_24h && (1..=12).contains(&parsed) {
                self.hour = to_24h(parsed, self.is_pm);
                self.error = None;
            }
        }
        self.hour_input = filtered;
    }

    pub fn set_minute_input(&mut self, raw: String) {
        let filtered = sanitize_digits(&raw, 2);
        if let Ok(parsed) = filtered.parse::<u8>()
            && parsed <= 59
        {
            self.minute = parsed;
            self.error = None;
        }
        self.minute_input = filtered;
    }

    pub fn set_pm(&mut self, pm: bool, use_24h: bool) {
        if self.is_pm == pm {
            return;
        }
        self.is_pm = pm;
        let h12 = match self.hour % 12 {
            0 => 12,
            h => h,
        };
        self.hour = to_24h(h12, pm);
        self.error = None;
        if use_24h {
            self.sync_time_inputs(use_24h);
        }
    }

    pub fn resolve_hour_minute(&self, use_24h: bool) -> Result<(u8, u8), String> {
        let hour_val = self
            .hour_input
            .trim()
            .parse::<u8>()
            .map_err(|_| "Enter a valid hour".to_string())?;
        let minute_val = self
            .minute_input
            .trim()
            .parse::<u8>()
            .map_err(|_| "Enter a valid minute (00-59)".to_string())?;

        if minute_val > 59 {
            return Err("Minute must be between 00 and 59".to_string());
        }

        let hour_24 = if use_24h {
            if hour_val > 23 {
                return Err("Hour must be between 00 and 23".to_string());
            }
            hour_val
        } else {
            if !(1..=12).contains(&hour_val) {
                return Err("Hour must be between 1 and 12".to_string());
            }
            to_24h(hour_val, self.is_pm)
        };

        Ok((hour_24, minute_val))
    }
}

#[derive(Debug, Clone)]
pub struct TimerCreatorDraft {
    pub label: String,
    pub hours: String,
    pub minutes: String,
    pub seconds: String,
    pub error: Option<String>,
}

impl Default for TimerCreatorDraft {
    fn default() -> Self {
        Self {
            label: String::new(),
            hours: String::new(),
            minutes: "5".to_string(),
            seconds: String::new(),
            error: None,
        }
    }
}

pub fn sanitize_digits(raw: &str, max_len: usize) -> String {
    raw.chars()
        .filter(|c| c.is_ascii_digit())
        .take(max_len)
        .collect()
}

fn to_24h(hour_12: u8, is_pm: bool) -> u8 {
    match (hour_12 % 12, is_pm) {
        (0, false) => 0,
        (0, true) => 12,
        (h, false) => h,
        (h, true) => h + 12,
    }
}

#[derive(Debug, Clone)]
pub enum Message {
    // Lifecycle, Window & Runtime
    Tick,
    ThemeTick,
    Ipc(IpcCommand),
    WindowResized(iced_core::Size),
    DragWindow,
    CloseRequested,
    Shortcut(Shortcut),
    SelectTab(ClockTab),
    Toggle24h,
    ToggleGlobalSound,
    DismissToast,

    // World Clocks
    ToggleWorldSearch,
    WorldSearchChanged(String),
    ClearWorldSearch,
    SubmitWorldSearch,
    AddWorldZone(String),
    RemoveWorldZone(chrono_tz::Tz),
    MoveWorldZoneUp(usize),
    MoveWorldZoneDown(usize),

    // Alarms
    OpenNewAlarm,
    OpenEditAlarm(String),
    CancelAlarmEditor,
    AlarmLabelChanged(String),
    AlarmHourChanged(String),
    AlarmMinuteChanged(String),
    AlarmStepHour(i8),
    AlarmStepMinute(i8),
    AlarmSetPm(bool),
    AlarmToggleDay(usize),
    AlarmSetPresetDays([bool; 7]),
    AlarmSetSnoozeMinutes(u16),
    AlarmToggleSound,
    TestAlarmSound,
    SaveAlarm,
    ToggleAlarmEnabled(String),
    CancelAlarmSnooze(String),
    DeleteAlarm(String),
    DismissCurrentAlarm,
    SnoozeCurrentAlarm,
    DismissAllAlarms,

    // Stopwatch
    StopwatchToggle,
    StopwatchLap,
    StopwatchReset,

    // Timers
    TimerPresetStart(u64),
    TimerDraftLabelChanged(String),
    TimerDraftHoursChanged(String),
    TimerDraftMinutesChanged(String),
    TimerDraftSecondsChanged(String),
    TimerCreateCustom,
    TimerToggle(String),
    TimerAddMinute(String),
    TimerReset(String),
    TimerRestart(String),
    TimerToggleSound(String),
    TimerDelete(String),
    DismissTimerNotice(String),
    DismissAllTimerNotices,
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn alarm_editor_converts_between_12h_and_24h_cleanly() {
        let mut editor = AlarmEditorState {
            editing_id: None,
            label: String::new(),
            hour: 0,
            minute: 15,
            hour_input: String::new(),
            minute_input: String::new(),
            is_pm: false,
            days: [false; 7],
            sound_enabled: true,
            snooze_minutes: DEFAULT_SNOOZE_MINUTES,
            error: None,
        };
        editor.sync_time_inputs(false);
        assert_eq!(editor.hour_input, "12");
        assert!(!editor.is_pm);
        assert_eq!(editor.resolve_hour_minute(false).unwrap(), (0, 15));

        editor.set_pm(true, false);
        assert_eq!(editor.resolve_hour_minute(false).unwrap(), (12, 15));

        editor.set_hour_input("7".into(), false);
        assert_eq!(editor.resolve_hour_minute(false).unwrap(), (19, 15));

        editor.sync_time_inputs(true);
        assert_eq!(editor.hour_input, "19");
        assert_eq!(editor.resolve_hour_minute(true).unwrap(), (19, 15));

        editor.set_hour_input("25".into(), true);
        assert!(editor.resolve_hour_minute(true).is_err());
    }

    #[test]
    fn alarm_editor_steppers_wrap_across_midnight() {
        let mut editor = AlarmEditorState {
            editing_id: None,
            label: String::new(),
            hour: 23,
            minute: 59,
            hour_input: "23".into(),
            minute_input: "59".into(),
            is_pm: true,
            days: [false; 7],
            sound_enabled: true,
            snooze_minutes: 15,
            error: None,
        };
        editor.step_minute(1, true);
        assert_eq!((editor.hour, editor.minute), (0, 0));

        editor.step_minute(-1, true);
        assert_eq!((editor.hour, editor.minute), (23, 59));

        editor.step_hour(1, true);
        assert_eq!((editor.hour, editor.minute), (0, 59));
        assert_eq!(editor.snooze_minutes, 15);
    }
}
