//! Recurring and one-shot alarm scheduling, snooze management, and ringing queue.

use crate::storage::{DEFAULT_SNOOZE_MINUTES, SavedAlarm};
use chrono::{DateTime, Datelike, Local, NaiveDate, NaiveTime, TimeDelta, TimeZone, Timelike};

pub const WEEKDAY_SHORT: [&str; 7] = ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"];
pub const WEEKDAY_LETTER: [&str; 7] = ["M", "T", "W", "T", "F", "S", "S"];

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
}

impl Alarm {
    pub fn new(
        label: String,
        hour: u8,
        minute: u8,
        days: [bool; 7],
        sound_enabled: bool,
    ) -> Self {
        Self {
            id: uuid::Uuid::new_v4().to_string(),
            label: label.trim().to_string(),
            hour: hour.min(23),
            minute: minute.min(59),
            days,
            enabled: true,
            sound_enabled,
            snooze_minutes: DEFAULT_SNOOZE_MINUTES,
            snoozed_until: None,
            last_triggered_minute: None,
        }
    }

    pub fn from_saved(saved: &SavedAlarm) -> Self {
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
            snoozed_until: None,
            last_triggered_minute: None,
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

    pub fn next_trigger(&self, now: DateTime<Local>) -> Option<DateTime<Local>> {
        if let Some(snoozed) = self.snoozed_until {
            return Some(snoozed);
        }
        if !self.enabled {
            return None;
        }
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
}

#[derive(Debug, Default)]
pub struct AlarmTickResult {
    pub newly_fired: Vec<RingingAlarm>,
    /// True when one-shot alarm auto-disable mutated persistent state.
    pub state_changed: bool,
}

#[derive(Debug, Default)]
pub struct AlarmStore {
    pub alarms: Vec<Alarm>,
    pub ringing: Vec<RingingAlarm>,
}

impl AlarmStore {
    pub fn from_saved(saved: &[SavedAlarm]) -> Self {
        let mut store = Self {
            alarms: saved.iter().map(Alarm::from_saved).collect(),
            ringing: Vec::new(),
        };
        store.sort_alarms();
        store
    }

    pub fn to_saved(&self) -> Vec<SavedAlarm> {
        self.alarms.iter().map(Alarm::to_saved).collect()
    }

    fn sort_alarms(&mut self) {
        self.alarms.sort_by(|a, b| {
            a.hour
                .cmp(&b.hour)
                .then_with(|| a.minute.cmp(&b.minute))
                .then_with(|| a.label.to_ascii_lowercase().cmp(&b.label.to_ascii_lowercase()))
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
    ) -> String {
        let alarm = Alarm::new(label, hour, minute, days, sound_enabled);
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
    ) -> bool {
        let Some(alarm) = self.alarms.iter_mut().find(|a| a.id == id) else {
            return false;
        };
        alarm.label = label.trim().to_string();
        alarm.hour = hour.min(23);
        alarm.minute = minute.min(59);
        alarm.days = days;
        alarm.sound_enabled = sound_enabled;
        alarm.snoozed_until = None;
        alarm.last_triggered_minute = None;
        self.sort_alarms();
        true
    }

    pub fn set_enabled(&mut self, id: &str, enabled: bool) -> bool {
        let Some(alarm) = self.alarms.iter_mut().find(|a| a.id == id) else {
            return false;
        };
        alarm.enabled = enabled;
        if !enabled {
            alarm.snoozed_until = None;
            alarm.last_triggered_minute = None;
            self.ringing.retain(|r| r.alarm_id != id);
        } else {
            alarm.last_triggered_minute = None;
        }
        true
    }

    pub fn cancel_snooze(&mut self, id: &str) -> bool {
        let Some(alarm) = self.alarms.iter_mut().find(|a| a.id == id) else {
            return false;
        };
        if alarm.snoozed_until.take().is_some() {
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

    pub fn tick(&mut self, now: DateTime<Local>) -> AlarmTickResult {
        let mut result = AlarmTickResult::default();
        let today = now.date_naive();
        let weekday_idx = today.weekday().num_days_from_monday() as usize;
        let now_hour = now.hour() as u8;
        let now_minute = now.minute() as u8;

        for alarm in &mut self.alarms {
            // 1. Check active snooze deadline first (works even for auto-disabled one-shot alarms).
            if let Some(snooze_at) = alarm.snoozed_until
                && now >= snooze_at
            {
                alarm.snoozed_until = None;
                let event = RingingAlarm {
                    alarm_id: alarm.id.clone(),
                    label: alarm.display_label().to_string(),
                    hour: now_hour,
                    minute: now_minute,
                    sound_enabled: alarm.sound_enabled,
                    snooze_minutes: alarm.snooze_minutes,
                    is_snooze_followup: true,
                };
                if !self.ringing.iter().any(|r| r.alarm_id == alarm.id) {
                    self.ringing.push(event.clone());
                }
                result.newly_fired.push(event);
                continue;
            }

            // 2. Check regular schedule.
            if !alarm.enabled {
                continue;
            }
            if alarm.hour != now_hour || alarm.minute != now_minute {
                continue;
            }
            let one_shot = alarm.is_one_shot();
            if !one_shot && !alarm.days[weekday_idx] {
                continue;
            }
            let minute_key = (today, alarm.hour, alarm.minute);
            if alarm.last_triggered_minute == Some(minute_key) {
                continue;
            }

            alarm.last_triggered_minute = Some(minute_key);
            alarm.snoozed_until = None;
            if one_shot {
                alarm.enabled = false;
                result.state_changed = true;
            }

            let event = RingingAlarm {
                alarm_id: alarm.id.clone(),
                label: alarm.display_label().to_string(),
                hour: alarm.hour,
                minute: alarm.minute,
                sound_enabled: alarm.sound_enabled,
                snooze_minutes: alarm.snooze_minutes,
                is_snooze_followup: false,
            };
            if !self.ringing.iter().any(|r| r.alarm_id == alarm.id) {
                self.ringing.push(event.clone());
            }
            result.newly_fired.push(event);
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

    pub fn snooze_current(&mut self, now: DateTime<Local>) -> Option<(RingingAlarm, DateTime<Local>)> {
        if self.ringing.is_empty() {
            return None;
        }
        let item = self.ringing.remove(0);
        let target = now + TimeDelta::minutes(item.snooze_minutes as i64);
        if let Some(alarm) = self.alarms.iter_mut().find(|a| a.id == item.alarm_id) {
            alarm.snoozed_until = Some(target);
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
    fn one_shot_alarm_auto_disables_deduplicates_and_supports_snooze() {
        let mut store = AlarmStore::default();
        let id = store.add("Wake up".into(), 7, 30, [false; 7], true);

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

        // Snooze schedules 9 minutes later even though one-shot disabled itself.
        let (_, snooze_target) = store.snooze_current(same_min).unwrap();
        assert!(!store.any_ringing());
        assert_eq!(snooze_target, same_min + TimeDelta::minutes(9));

        assert!(store.tick(snooze_target - TimeDelta::seconds(1)).newly_fired.is_empty());
        let snooze_res = store.tick(snooze_target);
        assert_eq!(snooze_res.newly_fired.len(), 1);
        assert!(snooze_res.newly_fired[0].is_snooze_followup);
        assert_eq!(snooze_res.newly_fired[0].alarm_id, id);

        store.dismiss_current();
        assert!(!store.any_ringing());
    }

    #[test]
    fn recurring_alarm_fires_only_on_matching_weekdays_and_stays_enabled() {
        // 2026-11-27 is a Friday (index 4).
        let mut store = AlarmStore::default();
        let mut friday_only = [false; 7];
        friday_only[4] = true;
        store.add("Friday Sync".into(), 10, 0, friday_only, true);

        let thursday = local_dt(2026, 11, 26, 10, 0, 0);
        assert!(store.tick(thursday).newly_fired.is_empty());

        let friday = local_dt(2026, 11, 27, 10, 0, 12);
        let res = store.tick(friday);
        assert_eq!(res.newly_fired.len(), 1);
        assert!(!res.state_changed);
        assert!(store.alarms[0].enabled);

        // Deduplicates within the same minute.
        assert!(store.tick(local_dt(2026, 11, 27, 10, 0, 50)).newly_fired.is_empty());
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
