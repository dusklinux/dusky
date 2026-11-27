//! Recurring and one-shot alarm scheduling, snooze management, ring auto-timeout,
//! ringing queue, and suspend/reboot catch-up with 5-minute freshness semantics.

use crate::storage::{DEFAULT_SNOOZE_MINUTES, SavedAlarm, SavedMinuteStamp, SavedRingingAlarm};
use chrono::{DateTime, Datelike, Local, NaiveDate, NaiveTime, TimeDelta, TimeZone, Timelike};
use std::collections::HashSet;

pub const WEEKDAY_SHORT: [&str; 7] = ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"];
pub const WEEKDAY_LETTER: [&str; 7] = ["M", "T", "W", "T", "F", "S", "S"];
pub const SNOOZE_PRESETS: &[u16] = &[5, DEFAULT_SNOOZE_MINUTES, 10, 15, 30];
pub const RING_TIMEOUT_MINUTES: i64 = 5;
pub const ALARM_MISSED_FRESHNESS_MINUTES: i64 = 5;

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct Alarm {
    pub id: String,
    pub label: String,
    pub hour: u8,
    pub minute: u8,
    /// Ordered Monday (`0`) through Sunday (`6`). All `false` means one-shot.
    pub days: [bool; 7],
    pub enabled: bool,
    pub sound_enabled: bool,
    pub snooze_minutes: u16,
    pub snoozed_until: Option<DateTime<Local>>,
    pub last_triggered_minute: Option<(NaiveDate, u8, u8)>,
    /// Indicator set when an unattended alarm auto-times out or was missed during power-off/suspend.
    pub missed: bool,
    /// Concrete local wall-clock target for enabled one-shot alarms so reboots never mis-schedule them.
    pub one_shot_target: Option<DateTime<Local>>,
}

impl Alarm {
    pub fn new(
        label: String,
        hour: u8,
        minute: u8,
        days: [bool; 7],
        sound_enabled: bool,
        snooze_minutes: u16,
    ) -> Self {
        Self {
            id: uuid::Uuid::new_v4().to_string(),
            label: label.trim().to_string(),
            hour: hour.min(23),
            minute: minute.min(59),
            days,
            enabled: true,
            sound_enabled,
            snooze_minutes: snooze_minutes.clamp(1, 120),
            snoozed_until: None,
            last_triggered_minute: None,
            missed: false,
            one_shot_target: None,
        }
    }

    pub fn from_saved(saved: &SavedAlarm) -> Self {
        let snoozed_until = saved
            .snoozed_until_unix_ms
            .and_then(|ms| Local.timestamp_millis_opt(ms).single());
        let last_triggered_minute = saved
            .last_triggered_minute
            .and_then(SavedMinuteStamp::to_date_hm);
        let one_shot_target = saved
            .one_shot_target_unix_ms
            .and_then(|ms| Local.timestamp_millis_opt(ms).single());

        Self {
            id: if saved.id.trim().is_empty() {
                uuid::Uuid::new_v4().to_string()
            } else {
                saved.id.clone()
            },
            label: saved.label.trim().to_string(),
            hour: saved.hour.min(23),
            minute: saved.minute.min(59),
            days: saved.days,
            enabled: saved.enabled,
            sound_enabled: saved.sound_enabled,
            snooze_minutes: saved.snooze_minutes.clamp(1, 120),
            snoozed_until,
            last_triggered_minute,
            missed: saved.missed,
            one_shot_target,
        }
    }

    pub fn to_saved(&self) -> SavedAlarm {
        SavedAlarm {
            id: self.id.clone(),
            label: self.label.clone(),
            hour: self.hour,
            minute: self.minute,
            days: self.days,
            enabled: self.enabled,
            sound_enabled: self.sound_enabled,
            snooze_minutes: self.snooze_minutes,
            snoozed_until_unix_ms: self.snoozed_until.map(|dt| dt.timestamp_millis()),
            last_triggered_minute: self
                .last_triggered_minute
                .map(|(date, hour, minute)| SavedMinuteStamp::from_date_hm(date, hour, minute)),
            missed: self.missed,
            one_shot_target_unix_ms: self.one_shot_target.map(|dt| dt.timestamp_millis()),
        }
    }

    pub fn is_one_shot(&self) -> bool {
        self.days.iter().all(|&active| !active)
    }

    pub fn display_label(&self) -> &str {
        if self.label.is_empty() {
            "Alarm"
        } else {
            &self.label
        }
    }

    pub fn repeat_summary(&self) -> String {
        if self.is_one_shot() {
            return "Once".to_string();
        }
        if self.days.iter().all(|&d| d) {
            return "Every day".to_string();
        }
        if self.days == [true, true, true, true, true, false, false] {
            return "Weekdays".to_string();
        }
        if self.days == [false, false, false, false, false, true, true] {
            return "Weekends".to_string();
        }
        let mut names = Vec::with_capacity(7);
        for (idx, active) in self.days.iter().enumerate() {
            if *active {
                names.push(WEEKDAY_SHORT[idx]);
            }
        }
        names.join(", ")
    }

    fn next_scheduled_after(&self, now: DateTime<Local>) -> Option<DateTime<Local>> {
        let target_time = NaiveTime::from_hms_opt(self.hour as u32, self.minute as u32, 0)?;

        for day_offset in 0..=7_i64 {
            let candidate_date = now.date_naive() + TimeDelta::days(day_offset);
            if !self.is_one_shot() {
                let weekday_idx = candidate_date.weekday().num_days_from_monday() as usize;
                if !self.days[weekday_idx] {
                    continue;
                }
            }
            if self.last_triggered_minute == Some((candidate_date, self.hour, self.minute)) {
                continue;
            }
            let naive_dt = candidate_date.and_time(target_time);
            let local_dt = match Local.from_local_datetime(&naive_dt) {
                chrono::LocalResult::Single(dt) => dt,
                chrono::LocalResult::Ambiguous(earliest, _) => earliest,
                chrono::LocalResult::None => continue,
            };
            if local_dt > now {
                return Some(local_dt);
            }
        }
        None
    }

    /// Finds the most recent scheduled local occurrence at or before `now` (within the past 7 days).
    fn most_recent_occurrence_at_or_before(&self, now: DateTime<Local>) -> Option<DateTime<Local>> {
        let target_time = NaiveTime::from_hms_opt(self.hour as u32, self.minute as u32, 0)?;

        for day_offset in 0..=7_i64 {
            let candidate_date = now.date_naive() - TimeDelta::days(day_offset);
            if !self.is_one_shot() {
                let weekday_idx = candidate_date.weekday().num_days_from_monday() as usize;
                if !self.days[weekday_idx] {
                    continue;
                }
            }
            let naive_dt = candidate_date.and_time(target_time);
            let local_dt = match Local.from_local_datetime(&naive_dt) {
                chrono::LocalResult::Single(dt) => dt,
                chrono::LocalResult::Ambiguous(earliest, _) => earliest,
                chrono::LocalResult::None => continue,
            };
            if local_dt <= now {
                return Some(local_dt);
            }
        }
        None
    }

    pub fn next_trigger(&self, now: DateTime<Local>) -> Option<DateTime<Local>> {
        if let Some(snoozed) = self.snoozed_until {
            return Some(snoozed);
        }
        if !self.enabled {
            return None;
        }
        if self.is_one_shot()
            && let Some(target) = self.one_shot_target
        {
            return Some(target);
        }
        self.next_scheduled_after(now)
    }

    pub fn next_trigger_summary(&self, now: DateTime<Local>) -> Option<String> {
        if let Some(snoozed) = self.snoozed_until {
            let delta = snoozed.signed_duration_since(now);
            return Some(format!("Snoozed · {}", format_eta(delta)));
        }
        let next = self.next_trigger(now)?;
        let delta = next.signed_duration_since(now);
        Some(format_eta(delta))
    }
}

fn format_eta(delta: TimeDelta) -> String {
    let secs = delta.num_seconds();
    if secs <= 0 {
        return "Now".to_string();
    }
    let total_mins = (secs + 59) / 60;
    let days = total_mins / (24 * 60);
    let hours = (total_mins % (24 * 60)) / 60;
    let mins = total_mins % 60;

    if days > 0 {
        if hours > 0 {
            format!("In {days}d {hours}h")
        } else {
            format!("In {days}d")
        }
    } else if hours > 0 {
        if mins > 0 {
            format!("In {hours}h {mins}m")
        } else {
            format!("In {hours}h")
        }
    } else if secs < 60 {
        "In <1m".to_string()
    } else {
        format!("In {mins}m")
    }
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct RingingAlarm {
    pub alarm_id: String,
    pub label: String,
    pub hour: u8,
    pub minute: u8,
    pub sound_enabled: bool,
    pub snooze_minutes: u16,
    pub is_snooze_followup: bool,
    pub ringing_since: DateTime<Local>,
}

impl RingingAlarm {
    fn from_saved(saved: &SavedRingingAlarm) -> Option<Self> {
        let ringing_since = Local
            .timestamp_millis_opt(saved.ringing_since_unix_ms)
            .single()?;
        Some(Self {
            alarm_id: saved.alarm_id.clone(),
            label: if saved.label.trim().is_empty() {
                "Alarm".to_string()
            } else {
                saved.label.clone()
            },
            hour: saved.hour.min(23),
            minute: saved.minute.min(59),
            sound_enabled: saved.sound_enabled,
            snooze_minutes: saved.snooze_minutes.clamp(1, 120),
            is_snooze_followup: saved.is_snooze_followup,
            ringing_since,
        })
    }

    fn to_saved(&self) -> SavedRingingAlarm {
        SavedRingingAlarm {
            alarm_id: self.alarm_id.clone(),
            label: self.label.clone(),
            hour: self.hour,
            minute: self.minute,
            sound_enabled: self.sound_enabled,
            snooze_minutes: self.snooze_minutes,
            is_snooze_followup: self.is_snooze_followup,
            ringing_since_unix_ms: self.ringing_since.timestamp_millis(),
        }
    }
}

#[derive(Debug, Default)]
pub struct AlarmTickResult {
    pub newly_fired: Vec<RingingAlarm>,
    pub timed_out: Vec<RingingAlarm>,
    /// True whenever any persistent alarm state changed (firing, recurring dedupe stamp,
    /// one-shot auto-disable, timeout, missed transition, snooze trigger, or target backfill).
    pub state_changed: bool,
}

#[derive(Debug, Default)]
pub struct AlarmStore {
    pub alarms: Vec<Alarm>,
    pub ringing: Vec<RingingAlarm>,
}

impl AlarmStore {
    pub fn from_saved(saved: &[SavedAlarm]) -> Self {
        Self::from_persisted(saved, &[])
    }

    pub fn from_persisted(
        saved_alarms: &[SavedAlarm],
        saved_ringing: &[SavedRingingAlarm],
    ) -> Self {
        let alarms: Vec<Alarm> = saved_alarms.iter().map(Alarm::from_saved).collect();
        let alarm_ids: HashSet<&str> = alarms.iter().map(|a| a.id.as_str()).collect();
        let mut seen_ringing = HashSet::new();
        let ringing = saved_ringing
            .iter()
            .filter(|r| {
                alarm_ids.contains(r.alarm_id.as_str()) && seen_ringing.insert(r.alarm_id.as_str())
            })
            .filter_map(RingingAlarm::from_saved)
            .collect();

        let mut store = Self { alarms, ringing };
        store.sort_alarms();
        store
    }

    pub fn to_saved(&self) -> Vec<SavedAlarm> {
        self.alarms.iter().map(Alarm::to_saved).collect()
    }

    pub fn ringing_to_saved(&self) -> Vec<SavedRingingAlarm> {
        self.ringing.iter().map(RingingAlarm::to_saved).collect()
    }

    fn sort_alarms(&mut self) {
        self.alarms.sort_by(|a, b| {
            a.hour
                .cmp(&b.hour)
                .then_with(|| a.minute.cmp(&b.minute))
                .then_with(|| {
                    a.label
                        .to_ascii_lowercase()
                        .cmp(&b.label.to_ascii_lowercase())
                })
                .then_with(|| a.id.cmp(&b.id))
        });
    }

    pub fn add(
        &mut self,
        label: String,
        hour: u8,
        minute: u8,
        days: [bool; 7],
        sound_enabled: bool,
        snooze_minutes: u16,
    ) -> String {
        let alarm = Alarm::new(label, hour, minute, days, sound_enabled, snooze_minutes);
        let id = alarm.id.clone();
        self.alarms.push(alarm);
        self.sort_alarms();
        id
    }

    pub fn add_at(
        &mut self,
        label: String,
        hour: u8,
        minute: u8,
        days: [bool; 7],
        sound_enabled: bool,
        snooze_minutes: u16,
        now: DateTime<Local>,
    ) -> String {
        let mut alarm = Alarm::new(label, hour, minute, days, sound_enabled, snooze_minutes);
        if alarm.is_one_shot() {
            alarm.one_shot_target = alarm.next_scheduled_after(now);
        }
        let id = alarm.id.clone();
        self.alarms.push(alarm);
        self.sort_alarms();
        id
    }

    pub fn update(
        &mut self,
        id: &str,
        label: String,
        hour: u8,
        minute: u8,
        days: [bool; 7],
        sound_enabled: bool,
        snooze_minutes: u16,
    ) -> bool {
        let Some(alarm) = self.alarms.iter_mut().find(|a| a.id == id) else {
            return false;
        };
        alarm.label = label.trim().to_string();
        alarm.hour = hour.min(23);
        alarm.minute = minute.min(59);
        alarm.days = days;
        alarm.sound_enabled = sound_enabled;
        alarm.snooze_minutes = snooze_minutes.clamp(1, 120);
        alarm.snoozed_until = None;
        alarm.last_triggered_minute = None;
        alarm.missed = false;
        alarm.one_shot_target = None;
        self.sort_alarms();
        true
    }

    #[allow(clippy::too_many_arguments)]
    pub fn update_at(
        &mut self,
        id: &str,
        label: String,
        hour: u8,
        minute: u8,
        days: [bool; 7],
        sound_enabled: bool,
        snooze_minutes: u16,
        now: DateTime<Local>,
    ) -> bool {
        if !self.update(id, label, hour, minute, days, sound_enabled, snooze_minutes) {
            return false;
        }
        if let Some(alarm) = self.alarms.iter_mut().find(|a| a.id == id)
            && alarm.enabled
            && alarm.is_one_shot()
        {
            alarm.one_shot_target = alarm.next_scheduled_after(now);
        }
        true
    }

    pub fn set_enabled(&mut self, id: &str, enabled: bool) -> bool {
        let Some(alarm) = self.alarms.iter_mut().find(|a| a.id == id) else {
            return false;
        };
        alarm.enabled = enabled;
        alarm.missed = false;
        if !enabled {
            alarm.snoozed_until = None;
            alarm.last_triggered_minute = None;
            alarm.one_shot_target = None;
            self.ringing.retain(|r| r.alarm_id != id);
        } else {
            alarm.last_triggered_minute = None;
            alarm.one_shot_target = None;
        }
        true
    }

    pub fn set_enabled_at(&mut self, id: &str, enabled: bool, now: DateTime<Local>) -> bool {
        if !self.set_enabled(id, enabled) {
            return false;
        }
        if enabled
            && let Some(alarm) = self.alarms.iter_mut().find(|a| a.id == id)
            && alarm.is_one_shot()
        {
            alarm.one_shot_target = alarm.next_scheduled_after(now);
        }
        true
    }

    pub fn cancel_snooze(&mut self, id: &str) -> bool {
        let Some(alarm) = self.alarms.iter_mut().find(|a| a.id == id) else {
            return false;
        };
        if alarm.snoozed_until.take().is_some() {
            alarm.missed = false;
            self.ringing.retain(|r| r.alarm_id != id);
            true
        } else {
            false
        }
    }

    pub fn remove(&mut self, id: &str) -> bool {
        let before = self.alarms.len();
        self.alarms.retain(|a| a.id != id);
        self.ringing.retain(|r| r.alarm_id != id);
        self.alarms.len() != before
    }

    /// Returns `true` if another alarm (excluding `exclude_id`) already uses `(hour, minute)`.
    pub fn has_duplicate_time(&self, hour: u8, minute: u8, exclude_id: Option<&str>) -> bool {
        self.alarms.iter().any(|alarm| {
            alarm.hour == hour && alarm.minute == minute && exclude_id != Some(alarm.id.as_str())
        })
    }

    pub fn alarm_eta_summary(&self, id: &str, now: DateTime<Local>) -> Option<String> {
        self.alarms
            .iter()
            .find(|a| a.id == id)
            .and_then(|a| a.next_trigger_summary(now))
    }

    /// Returns a compact summary of the soonest scheduled or snoozed alarm, e.g. `"Next in 6h 12m"`.
    pub fn next_active_summary(&self, now: DateTime<Local>) -> Option<String> {
        let earliest = self
            .alarms
            .iter()
            .filter_map(|alarm| alarm.next_trigger(now))
            .min()?;
        let eta = format_eta(earliest.signed_duration_since(now));
        Some(format!("Next {}", eta.to_ascii_lowercase()))
    }

    /// Returns the earliest UTC epoch-millisecond wake deadline across all enabled alarms,
    /// active snoozes, and currently ringing alarm auto-timeouts.
    pub fn next_deadline_unix_ms(&self, now: DateTime<Local>) -> Option<i64> {
        let next_schedule = self
            .alarms
            .iter()
            .filter_map(|alarm| alarm.next_trigger(now))
            .map(|dt| dt.timestamp_millis())
            .min();

        let next_timeout = self
            .ringing
            .iter()
            .map(|r| {
                (r.ringing_since + TimeDelta::minutes(RING_TIMEOUT_MINUTES)).timestamp_millis()
            })
            .min();

        match (next_schedule, next_timeout) {
            (Some(a), Some(b)) => Some(a.min(b)),
            (Some(a), None) => Some(a),
            (None, Some(b)) => Some(b),
            (None, None) => None,
        }
    }

    /// Standard live tick without cross-reboot catch-up history.
    pub fn tick(&mut self, now: DateTime<Local>) -> AlarmTickResult {
        self.reconcile_and_tick(now, None)
    }

    /// Evaluates ring auto-timeouts, snoozes, scheduled alarms, and suspend/reboot catch-up
    /// using the 5-minute freshness window (`<= 5m` fires normally, `> 5m` marks missed silently).
    pub fn reconcile_and_tick(
        &mut self,
        now: DateTime<Local>,
        last_evaluated_unix_ms: Option<i64>,
    ) -> AlarmTickResult {
        let mut result = AlarmTickResult::default();
        let timeout_delta = TimeDelta::minutes(RING_TIMEOUT_MINUTES);
        let freshness_delta = TimeDelta::minutes(ALARM_MISSED_FRESHNESS_MINUTES);

        // 0. Auto-dismiss any unattended ringing alarms past the ring timeout.
        let mut still_ringing = Vec::with_capacity(self.ringing.len());
        for active in self.ringing.drain(..) {
            if now.signed_duration_since(active.ringing_since) >= timeout_delta {
                if let Some(alarm) = self.alarms.iter_mut().find(|a| a.id == active.alarm_id) {
                    alarm.missed = true;
                }
                result.timed_out.push(active);
                result.state_changed = true;
            } else {
                still_ringing.push(active);
            }
        }
        self.ringing = still_ringing;

        let today = now.date_naive();
        let weekday_idx = today.weekday().num_days_from_monday() as usize;
        let now_hour = now.hour() as u8;
        let now_minute = now.minute() as u8;

        for alarm in &mut self.alarms {
            // 1. Check active snooze deadline first (works even for auto-disabled one-shot alarms).
            if let Some(snooze_at) = alarm.snoozed_until
                && now >= snooze_at
            {
                let overdue = now.signed_duration_since(snooze_at);
                alarm.snoozed_until = None;
                result.state_changed = true;

                if overdue <= freshness_delta {
                    alarm.missed = false;
                    let event = RingingAlarm {
                        alarm_id: alarm.id.clone(),
                        label: alarm.display_label().to_string(),
                        hour: now_hour,
                        minute: now_minute,
                        sound_enabled: alarm.sound_enabled,
                        snooze_minutes: alarm.snooze_minutes,
                        is_snooze_followup: true,
                        ringing_since: now,
                    };
                    if !self.ringing.iter().any(|r| r.alarm_id == alarm.id) {
                        self.ringing.push(event.clone());
                    }
                    result.newly_fired.push(event);
                } else {
                    alarm.missed = true;
                }
                continue;
            }

            // 2. Check regular schedule.
            if !alarm.enabled {
                continue;
            }

            let one_shot = alarm.is_one_shot();

            // 2A. One-shot alarm with explicit persisted target timestamp.
            if one_shot && let Some(target) = alarm.one_shot_target {
                if now < target {
                    continue;
                }
                let minute_key = (target.date_naive(), alarm.hour, alarm.minute);
                alarm.one_shot_target = None;
                alarm.snoozed_until = None;
                alarm.enabled = false;
                result.state_changed = true;

                if alarm.last_triggered_minute == Some(minute_key) {
                    continue;
                }
                alarm.last_triggered_minute = Some(minute_key);

                let overdue = now.signed_duration_since(target);
                if overdue <= freshness_delta {
                    alarm.missed = false;
                    let event = RingingAlarm {
                        alarm_id: alarm.id.clone(),
                        label: alarm.display_label().to_string(),
                        hour: alarm.hour,
                        minute: alarm.minute,
                        sound_enabled: alarm.sound_enabled,
                        snooze_minutes: alarm.snooze_minutes,
                        is_snooze_followup: false,
                        ringing_since: now,
                    };
                    if !self.ringing.iter().any(|r| r.alarm_id == alarm.id) {
                        self.ringing.push(event.clone());
                    }
                    result.newly_fired.push(event);
                } else {
                    alarm.missed = true;
                }
                continue;
            }

            // 2B. Exact current-minute match (covers live ticks and legacy v1 one-shot alarms).
            let matches_current_minute = alarm.hour == now_hour
                && alarm.minute == now_minute
                && (one_shot || alarm.days[weekday_idx]);
            if matches_current_minute {
                let minute_key = (today, alarm.hour, alarm.minute);
                if alarm.last_triggered_minute == Some(minute_key) {
                    continue;
                }
                alarm.last_triggered_minute = Some(minute_key);
                alarm.snoozed_until = None;
                alarm.missed = false;
                if one_shot {
                    alarm.enabled = false;
                    alarm.one_shot_target = None;
                }
                result.state_changed = true;

                let event = RingingAlarm {
                    alarm_id: alarm.id.clone(),
                    label: alarm.display_label().to_string(),
                    hour: alarm.hour,
                    minute: alarm.minute,
                    sound_enabled: alarm.sound_enabled,
                    snooze_minutes: alarm.snooze_minutes,
                    is_snooze_followup: false,
                    ringing_since: now,
                };
                if !self.ringing.iter().any(|r| r.alarm_id == alarm.id) {
                    self.ringing.push(event.clone());
                }
                result.newly_fired.push(event);
                continue;
            }

            // 2C. Suspend/reboot catch-up for recurring alarms or legacy v1 one-shot alarms
            // when a scheduled occurrence fell inside [last_evaluated, now].
            if let Some(last_eval_ms) = last_evaluated_unix_ms
                && let Some(occ) = alarm.most_recent_occurrence_at_or_before(now)
                && occ.timestamp_millis() >= last_eval_ms
            {
                let minute_key = (occ.date_naive(), alarm.hour, alarm.minute);
                if alarm.last_triggered_minute != Some(minute_key) {
                    alarm.last_triggered_minute = Some(minute_key);
                    alarm.snoozed_until = None;
                    if one_shot {
                        alarm.enabled = false;
                        alarm.one_shot_target = None;
                    }
                    result.state_changed = true;

                    let overdue = now.signed_duration_since(occ);
                    if overdue <= freshness_delta {
                        alarm.missed = false;
                        let event = RingingAlarm {
                            alarm_id: alarm.id.clone(),
                            label: alarm.display_label().to_string(),
                            hour: alarm.hour,
                            minute: alarm.minute,
                            sound_enabled: alarm.sound_enabled,
                            snooze_minutes: alarm.snooze_minutes,
                            is_snooze_followup: false,
                            ringing_since: now,
                        };
                        if !self.ringing.iter().any(|r| r.alarm_id == alarm.id) {
                            self.ringing.push(event.clone());
                        }
                        result.newly_fired.push(event);
                    } else {
                        alarm.missed = true;
                    }
                    continue;
                }
            }

            // 2D. Backfill concrete one-shot target for legacy v1 enabled alarms so future reboots are exact.
            if one_shot && alarm.one_shot_target.is_none() {
                alarm.one_shot_target = alarm.next_scheduled_after(now);
                if alarm.one_shot_target.is_some() {
                    result.state_changed = true;
                }
            }
        }

        result
    }

    pub fn dismiss_current(&mut self) -> Option<RingingAlarm> {
        if self.ringing.is_empty() {
            None
        } else {
            Some(self.ringing.remove(0))
        }
    }

    pub fn dismiss_all(&mut self) -> bool {
        if self.ringing.is_empty() {
            false
        } else {
            self.ringing.clear();
            true
        }
    }

    pub fn snooze_current(
        &mut self,
        now: DateTime<Local>,
    ) -> Option<(RingingAlarm, DateTime<Local>)> {
        if self.ringing.is_empty() {
            return None;
        }
        let item = self.ringing.remove(0);
        let target = now + TimeDelta::minutes(item.snooze_minutes as i64);
        if let Some(alarm) = self.alarms.iter_mut().find(|a| a.id == item.alarm_id) {
            alarm.snoozed_until = Some(target);
            alarm.missed = false;
        }
        Some((item, target))
    }

    pub fn any_ringing(&self) -> bool {
        !self.ringing.is_empty()
    }

    pub fn any_ringing_with_sound(&self) -> bool {
        self.ringing.iter().any(|r| r.sound_enabled)
    }

    pub fn active_count(&self) -> usize {
        self.alarms
            .iter()
            .filter(|a| a.enabled || a.snoozed_until.is_some())
            .count()
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn local_dt(year: i32, month: u32, day: u32, hour: u32, min: u32, sec: u32) -> DateTime<Local> {
        let naive = NaiveDate::from_ymd_opt(year, month, day)
            .unwrap()
            .and_hms_opt(hour, min, sec)
            .unwrap();
        Local.from_local_datetime(&naive).earliest().unwrap()
    }

    #[test]
    fn one_shot_alarm_auto_disables_deduplicates_and_supports_custom_snooze() {
        let mut store = AlarmStore::default();
        let id = store.add("Wake up".into(), 7, 30, [false; 7], true, 15);

        let before = local_dt(2026, 11, 27, 7, 29, 59);
        assert!(store.tick(before).newly_fired.is_empty());

        let fire_time = local_dt(2026, 11, 27, 7, 30, 0);
        let res = store.tick(fire_time);
        assert_eq!(res.newly_fired.len(), 1);
        assert!(res.state_changed);
        assert!(!store.alarms[0].enabled);
        assert!(store.any_ringing());
        assert!(store.any_ringing_with_sound());

        // Second tick in the same minute must not re-fire.
        let same_min = local_dt(2026, 11, 27, 7, 30, 45);
        assert!(store.tick(same_min).newly_fired.is_empty());

        // Snooze schedules 15 minutes later even though one-shot disabled itself.
        let (_, snooze_target) = store.snooze_current(same_min).unwrap();
        assert!(!store.any_ringing());
        assert_eq!(snooze_target, same_min + TimeDelta::minutes(15));

        assert!(
            store
                .tick(snooze_target - TimeDelta::seconds(1))
                .newly_fired
                .is_empty()
        );
        let snooze_res = store.tick(snooze_target);
        assert_eq!(snooze_res.newly_fired.len(), 1);
        assert!(snooze_res.state_changed);
        assert!(snooze_res.newly_fired[0].is_snooze_followup);
        assert_eq!(snooze_res.newly_fired[0].alarm_id, id);

        store.dismiss_current();
        assert!(!store.any_ringing());
    }

    #[test]
    fn recurring_alarm_fires_only_on_matching_weekdays_sets_state_changed_and_persists_dedupe() {
        // 2026-11-27 is a Friday (index 4).
        let mut store = AlarmStore::default();
        let mut friday_only = [false; 7];
        friday_only[4] = true;
        store.add(
            "Friday Sync".into(),
            10,
            0,
            friday_only,
            true,
            DEFAULT_SNOOZE_MINUTES,
        );

        let thursday = local_dt(2026, 11, 26, 10, 0, 0);
        let thu_res = store.tick(thursday);
        assert!(thu_res.newly_fired.is_empty());
        assert!(!thu_res.state_changed);

        let friday = local_dt(2026, 11, 27, 10, 0, 12);
        let res = store.tick(friday);
        assert_eq!(res.newly_fired.len(), 1);
        // Recurring firing must report state_changed so last_triggered_minute is persisted.
        assert!(res.state_changed);
        assert!(store.alarms[0].enabled);

        // Reloading from persisted state within the same minute must NOT double-fire.
        let saved_alarms = store.to_saved();
        let saved_ringing = store.ringing_to_saved();
        let mut reloaded = AlarmStore::from_persisted(&saved_alarms, &saved_ringing);
        assert!(reloaded.any_ringing());
        let same_min = local_dt(2026, 11, 27, 10, 0, 50);
        assert!(reloaded.tick(same_min).newly_fired.is_empty());
    }

    #[test]
    fn five_minute_freshness_window_fires_brief_suspend_and_silently_marks_stale_missed() {
        // One-shot alarm set for 07:30 on 2026-11-27.
        let created_at = local_dt(2026, 11, 27, 7, 0, 0);
        let mut fresh_store = AlarmStore::default();
        fresh_store.add_at(
            "Brief Suspend".into(),
            7,
            30,
            [false; 7],
            true,
            9,
            created_at,
        );

        // Resume at 07:34 (4 minutes overdue <= 5m): must fire normally and auto-disable.
        let resume_fresh = local_dt(2026, 11, 27, 7, 34, 0);
        let res_fresh =
            fresh_store.reconcile_and_tick(resume_fresh, Some(created_at.timestamp_millis()));
        assert_eq!(res_fresh.newly_fired.len(), 1);
        assert!(res_fresh.state_changed);
        assert!(!fresh_store.alarms[0].enabled);
        assert!(!fresh_store.alarms[0].missed);

        // Stale one-shot alarm missed by 6 minutes (> 5m): must mark missed + disable without firing.
        let mut stale_store = AlarmStore::default();
        stale_store.add_at(
            "Overnight Off".into(),
            7,
            30,
            [false; 7],
            true,
            9,
            created_at,
        );
        let resume_stale = local_dt(2026, 11, 27, 7, 36, 0);
        let res_stale =
            stale_store.reconcile_and_tick(resume_stale, Some(created_at.timestamp_millis()));
        assert!(res_stale.newly_fired.is_empty());
        assert!(res_stale.state_changed);
        assert!(!stale_store.alarms[0].enabled);
        assert!(stale_store.alarms[0].missed);

        // Stale snooze missed by > 5 minutes: clears snooze, marks missed, does NOT fire.
        let mut snooze_store = AlarmStore::default();
        snooze_store.add_at("Snoozed".into(), 7, 0, [false; 7], true, 10, created_at);
        snooze_store.alarms[0].enabled = false;
        snooze_store.alarms[0].snoozed_until = Some(local_dt(2026, 11, 27, 7, 10, 0));
        let boot_late = local_dt(2026, 11, 27, 8, 0, 0);
        let res_snooze =
            snooze_store.reconcile_and_tick(boot_late, Some(created_at.timestamp_millis()));
        assert!(res_snooze.newly_fired.is_empty());
        assert!(res_snooze.state_changed);
        assert_eq!(snooze_store.alarms[0].snoozed_until, None);
        assert!(snooze_store.alarms[0].missed);

        // Recurring alarm missed during brief 3-minute suspend fires; missed by 30m marks missed silently.
        let mut rec_store = AlarmStore::default();
        rec_store.add("Daily".into(), 7, 30, [true; 7], true, 9);
        let before_suspend = local_dt(2026, 11, 27, 7, 29, 0);
        let after_short = local_dt(2026, 11, 27, 7, 33, 0);
        let rec_fresh =
            rec_store.reconcile_and_tick(after_short, Some(before_suspend.timestamp_millis()));
        assert_eq!(rec_fresh.newly_fired.len(), 1);
        assert!(rec_fresh.state_changed);
        assert!(rec_store.alarms[0].enabled);

        let mut rec_stale_store = AlarmStore::default();
        rec_stale_store.add("Daily".into(), 7, 30, [true; 7], true, 9);
        let after_long = local_dt(2026, 11, 27, 8, 0, 0);
        let rec_stale =
            rec_stale_store.reconcile_and_tick(after_long, Some(before_suspend.timestamp_millis()));
        assert!(rec_stale.newly_fired.is_empty());
        assert!(rec_stale.state_changed);
        assert!(rec_stale_store.alarms[0].enabled);
        assert!(rec_stale_store.alarms[0].missed);
    }

    #[test]
    fn unattended_ringing_alarm_auto_times_out_after_five_minutes_and_marks_missed() {
        let mut store = AlarmStore::default();
        let id = store.add("Standup".into(), 9, 0, [false; 7], true, 10);

        let fired_at = local_dt(2026, 11, 27, 9, 0, 0);
        assert_eq!(store.tick(fired_at).newly_fired.len(), 1);
        assert!(store.any_ringing());
        assert!(!store.alarms[0].missed);

        // Just before 5 minutes: still ringing.
        let before_timeout =
            fired_at + TimeDelta::minutes(RING_TIMEOUT_MINUTES) - TimeDelta::seconds(1);
        let res_before = store.tick(before_timeout);
        assert!(res_before.timed_out.is_empty());
        assert!(store.any_ringing());

        // At 5 minutes: auto-dismissed and marked missed.
        let at_timeout = fired_at + TimeDelta::minutes(RING_TIMEOUT_MINUTES);
        let res_timeout = store.tick(at_timeout);
        assert_eq!(res_timeout.timed_out.len(), 1);
        assert!(res_timeout.state_changed);
        assert_eq!(res_timeout.timed_out[0].alarm_id, id);
        assert!(!store.any_ringing());
        assert!(store.alarms[0].missed);

        // Re-enabling clears missed flag.
        assert!(store.set_enabled(&id, true));
        assert!(!store.alarms[0].missed);
    }

    #[test]
    fn duplicate_time_detection_and_next_active_summary_work() {
        let mut store = AlarmStore::default();
        let id1 = store.add("Early".into(), 7, 15, [false; 7], true, 9);
        let _id2 = store.add("Late".into(), 11, 0, [false; 7], true, 9);

        assert!(store.has_duplicate_time(7, 15, None));
        assert!(!store.has_duplicate_time(7, 15, Some(&id1)));
        assert!(store.has_duplicate_time(11, 0, Some(&id1)));
        assert!(!store.has_duplicate_time(8, 0, None));

        let now = local_dt(2026, 11, 27, 6, 45, 0);
        assert_eq!(store.next_active_summary(now), Some("Next in 30m".into()));
        assert_eq!(store.alarm_eta_summary(&id1, now), Some("In 30m".into()));

        store.set_enabled(&id1, false);
        assert_eq!(
            store.next_active_summary(now),
            Some("Next in 4h 15m".into())
        );
    }

    #[test]
    fn repeat_summary_and_delete_while_ringing_behave_cleanly() {
        let mut store = AlarmStore::default();
        let id = store.add(
            "".into(),
            9,
            0,
            [true, true, true, true, true, false, false],
            true,
            DEFAULT_SNOOZE_MINUTES,
        );
        assert_eq!(store.alarms[0].display_label(), "Alarm");
        assert_eq!(store.alarms[0].repeat_summary(), "Weekdays");

        let friday = local_dt(2026, 11, 27, 9, 0, 0);
        assert_eq!(store.tick(friday).newly_fired.len(), 1);
        assert!(store.any_ringing());

        assert!(store.remove(&id));
        assert!(!store.any_ringing());
    }
}
