//! Central Iced 0.14 application state, adaptive tick subscriptions,
//! keyboard shortcut routing, full runtime persistence, on-demand systemd
//! service reconciliation, and clean shutdown orchestration.

use crate::model::alarm::AlarmStore;
use crate::model::alerts::AlertManager;
use crate::model::stopwatch::Stopwatch;
use crate::model::timer::{TimerStore, format_duration_compact, parse_hms_fields};
use crate::model::world::WorldClockStore;
use crate::model::{ClockTab, format_clock_time};
use crate::service::ServiceReconciler;
use crate::storage::{self, PersistedState, SCHEMA_VERSION};
use crate::theme::{AppTheme, ThemeStamp};
use crate::ui::{
    AlarmEditorState, Element, Message, Shortcut, TimerCreatorDraft, Toast, ToastKind, alarms,
    header, overlays, sanitize_digits, stopwatch, style, timers, world,
};
use crate::{IpcCommand, LaunchOptions, MIN_HEIGHT, MIN_WIDTH};
use chrono::{DateTime, Local};
use iced::{Subscription, Task, window};
use iced_core::{Event, Length, Size, event, keyboard};
use iced_widget::{Column, Stack, container};
use std::path::PathBuf;
use std::pin::Pin;
use std::time::{Duration, Instant};

const THEME_POLL_INTERVAL: Duration = Duration::from_millis(2000);
const HIGH_FREQ_TICK: Duration = Duration::from_millis(16);
const RESIZE_SAVE_DEBOUNCE: Duration = Duration::from_millis(400);
const TOAST_TTL: Duration = Duration::from_secs(3);

pub struct ClockApp {
    pub theme: AppTheme,
    theme_stamp: Option<ThemeStamp>,
    data_dir: PathBuf,
    state_revision: u64,
    service_reconciler: ServiceReconciler,
    pub active_tab: ClockTab,
    pub use_24h: bool,
    pub sound_enabled: bool,
    pub window_size: Size,
    size_dirty_at: Option<Instant>,
    pub now_local: DateTime<Local>,
    pub now_instant: Instant,
    last_alarm_check_epoch_sec: Option<i64>,
    pub world: WorldClockStore,
    pub world_search_open: bool,
    pub world_search_query: String,
    pub alarms: AlarmStore,
    pub alarm_editor: Option<AlarmEditorState>,
    pub stopwatch: Stopwatch,
    pub timers: TimerStore,
    pub timer_draft: TimerCreatorDraft,
    alerts: AlertManager,
    pub toast: Option<Toast>,
}

impl ClockApp {
    pub fn boot(options: LaunchOptions) -> (Self, Task<Message>) {
        let manage_service = options.data_dir.is_none();
        let data_dir = storage::resolve_data_dir(options.data_dir.as_deref());
        let persisted = storage::load_state(&data_dir);
        let (theme, theme_stamp) = AppTheme::load_with_stamp();
        let (init_w, init_h) = options.resolved_window_size(persisted.window_size);

        let now_local = Local::now();
        let now_unix_ms = now_local.timestamp_millis();
        let now_instant = Instant::now();

        let stopwatch = Stopwatch::from_saved(&persisted.stopwatch, now_instant, now_unix_ms);
        let (timers, fresh_timer_alerts, timers_mutated) = TimerStore::from_persisted(
            &persisted.timers,
            &persisted.completed_notices,
            now_instant,
            now_unix_ms,
        );
        let mut alarms = AlarmStore::from_persisted(&persisted.alarms, &persisted.ringing_alarms);
        let alarm_boot_res = alarms.reconcile_and_tick(now_local, persisted.last_evaluated_unix_ms);

        let mut alerts = AlertManager::new();
        for notice in fresh_timer_alerts {
            let body = format!(
                "{} ({}) has finished",
                notice.label,
                format_duration_compact(notice.initial_secs)
            );
            alerts.notify_timer_complete(
                "Timer Complete",
                &body,
                persisted.sound_enabled && notice.sound_enabled,
            );
        }

        for fired in alarm_boot_res.newly_fired {
            let time_str = format_clock_time(fired.hour, fired.minute, None, persisted.use_24h);
            let body = if fired.is_snooze_followup {
                format!("{time_str} · Snoozed alarm")
            } else {
                time_str
            };
            alerts.notify_alarm(
                &fired.label,
                &body,
                persisted.sound_enabled && fired.sound_enabled,
            );
        }

        // Resume alarm audio seamlessly if an active ringing alarm was handed off from the daemon.
        if persisted.sound_enabled && alarms.any_ringing_with_sound() {
            alerts.ensure_alarm_sound_loop();
        }

        let mut app = Self {
            theme,
            theme_stamp,
            data_dir,
            state_revision: persisted.revision,
            service_reconciler: ServiceReconciler::new(manage_service),
            active_tab: options.initial_tab.unwrap_or(persisted.active_tab),
            use_24h: persisted.use_24h,
            sound_enabled: persisted.sound_enabled,
            window_size: Size::new(init_w, init_h),
            size_dirty_at: None,
            now_local,
            now_instant,
            last_alarm_check_epoch_sec: Some(now_local.timestamp()),
            world: WorldClockStore::from_saved(&persisted.world_zones),
            world_search_open: false,
            world_search_query: String::new(),
            alarms,
            alarm_editor: None,
            stopwatch,
            timers,
            timer_draft: TimerCreatorDraft::default(),
            alerts,
            toast: None,
        };

        if !alarm_boot_res.timed_out.is_empty() {
            if alarm_boot_res.timed_out.len() == 1 {
                app.show_toast(
                    ToastKind::Warning,
                    format!(
                        "Alarm '{}' timed out (missed)",
                        alarm_boot_res.timed_out[0].label
                    ),
                );
            } else {
                app.show_toast(
                    ToastKind::Warning,
                    format!(
                        "{} alarms timed out (missed)",
                        alarm_boot_res.timed_out.len()
                    ),
                );
            }
        }

        if timers_mutated || alarm_boot_res.state_changed {
            app.persist_now();
        } else {
            let state = app.snapshot_persisted_state(now_instant, now_unix_ms);
            app.service_reconciler
                .request(storage::needs_background_service(&state));
        }

        (app, Task::none())
    }

    pub fn update(&mut self, message: Message) -> Task<Message> {
        match message {
            Message::Tick => {
                self.now_instant = Instant::now();
                self.now_local = Local::now();
                let now_unix_ms = self.now_local.timestamp_millis();
                self.alerts.reap_notifications();

                if let Some(toast) = &self.toast
                    && self.now_instant >= toast.expires_at
                {
                    self.toast = None;
                }

                let mut needs_persist = false;

                if let Some(dirty_at) = self.size_dirty_at
                    && self.now_instant.saturating_duration_since(dirty_at) >= RESIZE_SAVE_DEBOUNCE
                {
                    self.size_dirty_at = None;
                    needs_persist = true;
                }

                // Evaluate countdown timers at full tick resolution.
                let newly_completed = self.timers.tick_at(self.now_instant, now_unix_ms);
                if !newly_completed.is_empty() {
                    needs_persist = true;
                    for notice in newly_completed {
                        let body = format!(
                            "{} ({}) has finished",
                            notice.label,
                            format_duration_compact(notice.initial_secs)
                        );
                        self.alerts.notify_timer_complete(
                            "Timer Complete",
                            &body,
                            self.sound_enabled && notice.sound_enabled,
                        );
                    }
                }

                // Evaluate wall-clock alarms at most once per local second.
                let epoch_sec = self.now_local.timestamp();
                if self.last_alarm_check_epoch_sec != Some(epoch_sec) {
                    self.last_alarm_check_epoch_sec = Some(epoch_sec);
                    let alarm_res = self.alarms.tick(self.now_local);

                    if !alarm_res.timed_out.is_empty() {
                        if !self.alarms.any_ringing_with_sound() {
                            self.alerts.stop_alarm_sound();
                        }
                        if alarm_res.timed_out.len() == 1 {
                            self.show_toast(
                                ToastKind::Warning,
                                format!(
                                    "Alarm '{}' timed out (missed)",
                                    alarm_res.timed_out[0].label
                                ),
                            );
                        } else {
                            self.show_toast(
                                ToastKind::Warning,
                                format!("{} alarms timed out (missed)", alarm_res.timed_out.len()),
                            );
                        }
                    }

                    for fired in alarm_res.newly_fired {
                        let time_str =
                            format_clock_time(fired.hour, fired.minute, None, self.use_24h);
                        let body = if fired.is_snooze_followup {
                            format!("{time_str} · Snoozed alarm")
                        } else {
                            time_str
                        };
                        self.alerts.notify_alarm(
                            &fired.label,
                            &body,
                            self.sound_enabled && fired.sound_enabled,
                        );
                    }
                    if alarm_res.state_changed {
                        needs_persist = true;
                    }
                }

                if needs_persist {
                    self.persist_now();
                }
                Task::none()
            }

            Message::ThemeTick => {
                if let Some((new_theme, new_stamp)) =
                    AppTheme::load_if_changed(self.theme_stamp.as_ref())
                {
                    self.theme = new_theme;
                    self.theme_stamp = Some(new_stamp);
                }
                Task::none()
            }

            Message::Ipc(cmd) => match cmd {
                IpcCommand::Focus => focus_window_task(),
                IpcCommand::Toggle => self.shutdown_and_exit(),
                IpcCommand::SelectTab(tab) => {
                    self.active_tab = tab;
                    self.persist_now();
                    focus_window_task()
                }
            },

            Message::WindowResized(size) => {
                if size.width >= MIN_WIDTH && size.height >= MIN_HEIGHT {
                    self.window_size = size;
                    self.size_dirty_at = Some(Instant::now());
                }
                Task::none()
            }

            Message::DragWindow => {
                window::latest().then(|id| id.map_or_else(Task::none, window::drag))
            }

            Message::CloseRequested => self.shutdown_and_exit(),

            Message::Shortcut(shortcut) => self.handle_shortcut(shortcut),

            Message::SelectTab(tab) => {
                if self.active_tab != tab {
                    self.active_tab = tab;
                    self.persist_now();
                }
                Task::none()
            }

            Message::Toggle24h => {
                self.use_24h = !self.use_24h;
                if let Some(editor) = &mut self.alarm_editor {
                    editor.sync_time_inputs(self.use_24h);
                }
                self.persist_now();
                self.show_toast(
                    ToastKind::Info,
                    if self.use_24h {
                        "Switched to 24-hour clock"
                    } else {
                        "Switched to 12-hour clock"
                    },
                );
                Task::none()
            }

            Message::ToggleGlobalSound => {
                self.sound_enabled = !self.sound_enabled;
                if !self.sound_enabled {
                    self.alerts.stop_all_sound();
                } else if self.alarms.any_ringing_with_sound() {
                    self.alerts.ensure_alarm_sound_loop();
                }
                self.persist_now();
                self.show_toast(
                    ToastKind::Info,
                    if self.sound_enabled {
                        "Alert sounds enabled"
                    } else {
                        "Alert sounds muted"
                    },
                );
                Task::none()
            }

            Message::DismissToast => {
                self.toast = None;
                Task::none()
            }

            // ── World Clocks ────────────────────────────────────────────────
            Message::ToggleWorldSearch => {
                self.world_search_open = !self.world_search_open;
                if self.world_search_open {
                    iced::widget::operation::focus(world::search_input_id())
                } else {
                    self.world_search_query.clear();
                    Task::none()
                }
            }

            Message::WorldSearchChanged(query) => {
                self.world_search_query = query;
                self.world_search_open = true;
                Task::none()
            }

            Message::ClearWorldSearch => {
                self.world_search_query.clear();
                iced::widget::operation::focus(world::search_input_id())
            }

            Message::SubmitWorldSearch => {
                if let Some(iana) = self.world.first_unadded_match(&self.world_search_query) {
                    if self.world.add_zone(iana) {
                        self.world_search_query.clear();
                        self.world_search_open = false;
                        self.persist_now();
                        self.show_toast(
                            ToastKind::Success,
                            format!("Added {}", crate::model::world::format_city_name(iana)),
                        );
                    }
                } else if !self.world_search_query.trim().is_empty() {
                    self.show_toast(ToastKind::Info, "No new matching timezone to add");
                }
                Task::none()
            }

            Message::AddWorldZone(tz_id) => {
                if self.world.add_zone(&tz_id) {
                    self.world_search_query.clear();
                    self.world_search_open = false;
                    self.persist_now();
                    self.show_toast(
                        ToastKind::Success,
                        format!("Added {}", crate::model::world::format_city_name(&tz_id)),
                    );
                } else {
                    self.show_toast(ToastKind::Info, "Timezone already added");
                }
                Task::none()
            }

            Message::RemoveWorldZone(tz) => {
                if self.world.remove_zone(tz) {
                    self.persist_now();
                }
                Task::none()
            }

            Message::MoveWorldZoneUp(index) => {
                if self.world.move_up(index) {
                    self.persist_now();
                }
                Task::none()
            }

            Message::MoveWorldZoneDown(index) => {
                if self.world.move_down(index) {
                    self.persist_now();
                }
                Task::none()
            }

            // ── Alarms ──────────────────────────────────────────────────────
            Message::OpenNewAlarm => {
                self.now_local = Local::now();
                self.alarm_editor = Some(AlarmEditorState::new_default(
                    self.now_local,
                    self.use_24h,
                    self.sound_enabled,
                ));
                Task::none()
            }

            Message::OpenEditAlarm(id) => {
                if let Some(alarm) = self.alarms.alarms.iter().find(|a| a.id == id) {
                    self.alarm_editor = Some(AlarmEditorState::from_alarm(alarm, self.use_24h));
                }
                Task::none()
            }

            Message::CancelAlarmEditor => {
                self.alarm_editor = None;
                if !self.alarms.any_ringing_with_sound() {
                    self.alerts.stop_all_sound();
                }
                Task::none()
            }

            Message::AlarmLabelChanged(label) => {
                if let Some(editor) = &mut self.alarm_editor {
                    editor.label = label;
                }
                Task::none()
            }

            Message::AlarmHourChanged(raw) => {
                if let Some(editor) = &mut self.alarm_editor {
                    editor.set_hour_input(raw, self.use_24h);
                }
                Task::none()
            }

            Message::AlarmMinuteChanged(raw) => {
                if let Some(editor) = &mut self.alarm_editor {
                    editor.set_minute_input(raw);
                }
                Task::none()
            }

            Message::AlarmStepHour(delta) => {
                if let Some(editor) = &mut self.alarm_editor {
                    editor.step_hour(delta, self.use_24h);
                }
                Task::none()
            }

            Message::AlarmStepMinute(delta) => {
                if let Some(editor) = &mut self.alarm_editor {
                    editor.step_minute(delta, self.use_24h);
                }
                Task::none()
            }

            Message::AlarmSetPm(pm) => {
                if let Some(editor) = &mut self.alarm_editor {
                    editor.set_pm(pm, self.use_24h);
                }
                Task::none()
            }

            Message::AlarmToggleDay(idx) => {
                if let Some(editor) = &mut self.alarm_editor
                    && idx < 7
                {
                    editor.days[idx] = !editor.days[idx];
                }
                Task::none()
            }

            Message::AlarmSetPresetDays(days) => {
                if let Some(editor) = &mut self.alarm_editor {
                    editor.days = days;
                }
                Task::none()
            }

            Message::AlarmSetSnoozeMinutes(mins) => {
                if let Some(editor) = &mut self.alarm_editor {
                    editor.snooze_minutes = mins.clamp(1, 120);
                }
                Task::none()
            }

            Message::AlarmToggleSound => {
                if let Some(editor) = &mut self.alarm_editor {
                    editor.sound_enabled = !editor.sound_enabled;
                    if !editor.sound_enabled && !self.alarms.any_ringing_with_sound() {
                        self.alerts.stop_all_sound();
                    }
                }
                Task::none()
            }

            Message::TestAlarmSound => {
                if !self.sound_enabled {
                    self.show_toast(ToastKind::Warning, "Global alert sounds are muted");
                } else if !self.alerts.preview_alarm_sound() {
                    self.show_toast(
                        ToastKind::Warning,
                        "No audio player or alarm sound available",
                    );
                }
                Task::none()
            }

            Message::SaveAlarm => {
                let Some(editor) = self.alarm_editor.clone() else {
                    return Task::none();
                };
                match editor.resolve_hour_minute(self.use_24h) {
                    Ok((hour, minute)) => {
                        self.now_local = Local::now();
                        let saved_id = if let Some(existing_id) = editor.editing_id {
                            self.alarms.update_at(
                                &existing_id,
                                editor.label,
                                hour,
                                minute,
                                editor.days,
                                editor.sound_enabled,
                                editor.snooze_minutes,
                                self.now_local,
                            );
                            let msg = self
                                .alarms
                                .alarm_eta_summary(&existing_id, self.now_local)
                                .map(|eta| format!("Alarm updated · {eta}"))
                                .unwrap_or_else(|| "Alarm updated".to_string());
                            self.show_toast(ToastKind::Success, msg);
                            existing_id
                        } else {
                            let new_id = self.alarms.add_at(
                                editor.label,
                                hour,
                                minute,
                                editor.days,
                                editor.sound_enabled,
                                editor.snooze_minutes,
                                self.now_local,
                            );
                            let msg = self
                                .alarms
                                .alarm_eta_summary(&new_id, self.now_local)
                                .map(|eta| format!("Alarm set · {eta}"))
                                .unwrap_or_else(|| "Alarm added".to_string());
                            self.show_toast(ToastKind::Success, msg);
                            new_id
                        };
                        let _ = saved_id;
                        self.alarm_editor = None;
                        if !self.alarms.any_ringing_with_sound() {
                            self.alerts.stop_all_sound();
                        }
                        self.persist_now();
                    }
                    Err(msg) => {
                        if let Some(ed) = &mut self.alarm_editor {
                            ed.error = Some(msg);
                        }
                    }
                }
                Task::none()
            }

            Message::ToggleAlarmEnabled(id) => {
                let target_enabled = self
                    .alarms
                    .alarms
                    .iter()
                    .find(|a| a.id == id)
                    .map(|a| !a.enabled);
                if let Some(enabled) = target_enabled {
                    self.now_local = Local::now();
                    self.alarms.set_enabled_at(&id, enabled, self.now_local);
                    if enabled {
                        if let Some(eta) = self.alarms.alarm_eta_summary(&id, self.now_local) {
                            self.show_toast(ToastKind::Info, format!("Alarm set · {eta}"));
                        }
                    } else if !self.alarms.any_ringing_with_sound() {
                        self.alerts.stop_alarm_sound();
                    }
                    self.persist_now();
                }
                Task::none()
            }

            Message::CancelAlarmSnooze(id) => {
                if self.alarms.cancel_snooze(&id) {
                    if !self.alarms.any_ringing_with_sound() {
                        self.alerts.stop_alarm_sound();
                    }
                    self.persist_now();
                    self.show_toast(ToastKind::Info, "Snooze cancelled");
                }
                Task::none()
            }

            Message::DeleteAlarm(id) => {
                if self.alarms.remove(&id) {
                    if self
                        .alarm_editor
                        .as_ref()
                        .and_then(|ed| ed.editing_id.as_deref())
                        == Some(id.as_str())
                    {
                        self.alarm_editor = None;
                    }
                    if !self.alarms.any_ringing_with_sound() {
                        self.alerts.stop_alarm_sound();
                    }
                    self.persist_now();
                }
                Task::none()
            }

            Message::DismissCurrentAlarm => {
                if self.alarms.dismiss_current().is_some() {
                    if !self.alarms.any_ringing_with_sound() {
                        self.alerts.stop_alarm_sound();
                    }
                    self.persist_now();
                }
                Task::none()
            }

            Message::SnoozeCurrentAlarm => {
                self.now_local = Local::now();
                if let Some((alarm, _)) = self.alarms.snooze_current(self.now_local) {
                    if !self.alarms.any_ringing_with_sound() {
                        self.alerts.stop_alarm_sound();
                    }
                    self.persist_now();
                    self.show_toast(
                        ToastKind::Info,
                        format!("Snoozed '{}' for {} min", alarm.label, alarm.snooze_minutes),
                    );
                }
                Task::none()
            }

            Message::DismissAllAlarms => {
                if self.alarms.dismiss_all() {
                    self.alerts.stop_alarm_sound();
                    self.persist_now();
                }
                Task::none()
            }

            // ── Stopwatch ───────────────────────────────────────────────────
            Message::StopwatchToggle => {
                self.now_instant = Instant::now();
                self.stopwatch.toggle_at(self.now_instant);
                self.persist_now();
                Task::none()
            }

            Message::StopwatchLap => {
                self.now_instant = Instant::now();
                if self.stopwatch.lap_at(self.now_instant).is_some() {
                    self.persist_now();
                }
                Task::none()
            }

            Message::StopwatchReset => {
                self.now_instant = Instant::now();
                if !self.stopwatch.is_idle() {
                    self.stopwatch.reset();
                    self.persist_now();
                }
                Task::none()
            }

            // ── Timers ──────────────────────────────────────────────────────
            Message::TimerPresetStart(secs) => {
                self.now_instant = Instant::now();
                if self
                    .timers
                    .add_and_start_at(
                        String::new(),
                        Duration::from_secs(secs),
                        self.sound_enabled,
                        self.now_instant,
                    )
                    .is_some()
                {
                    self.persist_now();
                }
                Task::none()
            }

            Message::TimerDraftLabelChanged(label) => {
                self.timer_draft.label = label;
                self.timer_draft.error = None;
                Task::none()
            }

            Message::TimerDraftHoursChanged(raw) => {
                self.timer_draft.hours = sanitize_digits(&raw, 2);
                self.timer_draft.error = None;
                Task::none()
            }

            Message::TimerDraftMinutesChanged(raw) => {
                self.timer_draft.minutes = sanitize_digits(&raw, 2);
                self.timer_draft.error = None;
                Task::none()
            }

            Message::TimerDraftSecondsChanged(raw) => {
                self.timer_draft.seconds = sanitize_digits(&raw, 2);
                self.timer_draft.error = None;
                Task::none()
            }

            Message::TimerCreateCustom => {
                match parse_hms_fields(
                    &self.timer_draft.hours,
                    &self.timer_draft.minutes,
                    &self.timer_draft.seconds,
                ) {
                    Ok(duration) => {
                        self.now_instant = Instant::now();
                        let label = self.timer_draft.label.trim().to_string();
                        if self
                            .timers
                            .add_and_start_at(label, duration, self.sound_enabled, self.now_instant)
                            .is_some()
                        {
                            self.timer_draft.label.clear();
                            self.timer_draft.error = None;
                            self.persist_now();
                        }
                    }
                    Err(err) => {
                        self.timer_draft.error = Some(err);
                    }
                }
                Task::none()
            }

            Message::TimerToggle(id) => {
                self.now_instant = Instant::now();
                if self.timers.toggle_at(&id, self.now_instant) {
                    self.persist_now();
                }
                Task::none()
            }

            Message::TimerAddMinute(id) => {
                self.now_instant = Instant::now();
                if self
                    .timers
                    .add_time_at(&id, Duration::from_secs(60), self.now_instant)
                {
                    self.persist_now();
                }
                Task::none()
            }

            Message::TimerReset(id) => {
                self.now_instant = Instant::now();
                if self.timers.reset(&id) {
                    self.persist_now();
                }
                Task::none()
            }

            Message::TimerRestart(id) => {
                self.now_instant = Instant::now();
                if self.timers.restart_at(&id, self.now_instant) {
                    self.persist_now();
                }
                Task::none()
            }

            Message::TimerToggleSound(id) => {
                if self.timers.toggle_sound(&id) {
                    self.persist_now();
                }
                Task::none()
            }

            Message::TimerDelete(id) => {
                if self.timers.remove(&id) {
                    self.persist_now();
                }
                Task::none()
            }

            Message::DismissTimerNotice(id) => {
                if self.timers.dismiss_notice(&id) {
                    if self.timers.completed_notices.is_empty()
                        && !self.alarms.any_ringing_with_sound()
                    {
                        self.alerts.stop_all_sound();
                    }
                    self.persist_now();
                }
                Task::none()
            }

            Message::DismissAllTimerNotices => {
                if self.timers.dismiss_all_notices() {
                    if !self.alarms.any_ringing_with_sound() {
                        self.alerts.stop_all_sound();
                    }
                    self.persist_now();
                }
                Task::none()
            }
        }
    }

    pub fn view(&self) -> Element<'_, Message> {
        let mut shell_col = Column::new().width(Length::Fill).height(Length::Fill);
        shell_col = shell_col.push(header::view(self));

        if !self.timers.completed_notices.is_empty() {
            shell_col = shell_col.push(overlays::timer_completion_banner(self));
        }

        let body = match self.active_tab {
            ClockTab::World => world::view(self),
            ClockTab::Alarms => alarms::view(self),
            ClockTab::Stopwatch => stopwatch::view(self),
            ClockTab::Timers => timers::view(self),
        };
        shell_col = shell_col.push(container(body).width(Length::Fill).height(Length::Fill));

        let base = container(shell_col)
            .width(Length::Fill)
            .height(Length::Fill)
            .style(style::root_shell(self.theme));

        let mut layers = Stack::new()
            .width(Length::Fill)
            .height(Length::Fill)
            .push(base);

        if self.toast.is_some() {
            layers = layers.push(overlays::toast_overlay(self));
        }

        if self.alarm_editor.is_some() {
            layers = layers.push(alarms::editor_modal(self));
        }

        if self.alarms.any_ringing() {
            layers = layers.push(overlays::ringing_alarm_overlay(self));
        }

        layers.into()
    }

    pub fn subscription(&self) -> Subscription<Message> {
        let needs_high_freq = self.stopwatch.is_running() || self.timers.any_running();

        Subscription::batch([
            Subscription::run(ipc_stream),
            Subscription::run(theme_poll_stream),
            Subscription::run_with(needs_high_freq, clock_tick_stream),
            iced::event::listen_with(handle_runtime_event),
        ])
    }

    fn handle_shortcut(&mut self, shortcut: Shortcut) -> Task<Message> {
        match shortcut {
            Shortcut::Quit => self.shutdown_and_exit(),
            Shortcut::New => {
                if self.alarm_editor.is_some() || self.alarms.any_ringing() {
                    return Task::none();
                }
                match self.active_tab {
                    ClockTab::World => {
                        self.world_search_open = true;
                        iced::widget::operation::focus(world::search_input_id())
                    }
                    ClockTab::Alarms => {
                        self.now_local = Local::now();
                        self.alarm_editor = Some(AlarmEditorState::new_default(
                            self.now_local,
                            self.use_24h,
                            self.sound_enabled,
                        ));
                        Task::none()
                    }
                    ClockTab::Stopwatch | ClockTab::Timers => Task::none(),
                }
            }
            Shortcut::Tab(tab) => {
                if self.alarm_editor.is_none()
                    && !self.alarms.any_ringing()
                    && self.active_tab != tab
                {
                    self.active_tab = tab;
                    self.persist_now();
                }
                Task::none()
            }
            Shortcut::Escape => {
                if self.alarms.any_ringing() {
                    if self.alarms.dismiss_current().is_some() {
                        if !self.alarms.any_ringing_with_sound() {
                            self.alerts.stop_alarm_sound();
                        }
                        self.persist_now();
                    }
                } else if self.alarm_editor.is_some() {
                    self.alarm_editor = None;
                    if !self.alarms.any_ringing_with_sound() {
                        self.alerts.stop_all_sound();
                    }
                } else if self.world_search_open {
                    self.world_search_open = false;
                    self.world_search_query.clear();
                } else if !self.timers.completed_notices.is_empty() {
                    self.timers.dismiss_all_notices();
                    if !self.alarms.any_ringing_with_sound() {
                        self.alerts.stop_all_sound();
                    }
                    self.persist_now();
                } else if self.toast.is_some() {
                    self.toast = None;
                }
                Task::none()
            }
            Shortcut::Space => {
                if self.active_tab == ClockTab::Stopwatch
                    && self.alarm_editor.is_none()
                    && !self.alarms.any_ringing()
                {
                    self.now_instant = Instant::now();
                    self.stopwatch.toggle_at(self.now_instant);
                    self.persist_now();
                }
                Task::none()
            }
            Shortcut::Lap => {
                if self.active_tab == ClockTab::Stopwatch
                    && self.alarm_editor.is_none()
                    && !self.alarms.any_ringing()
                {
                    self.now_instant = Instant::now();
                    if self.stopwatch.lap_at(self.now_instant).is_some() {
                        self.persist_now();
                    }
                }
                Task::none()
            }
            Shortcut::Reset => {
                if self.active_tab == ClockTab::Stopwatch
                    && self.alarm_editor.is_none()
                    && !self.alarms.any_ringing()
                    && !self.stopwatch.is_idle()
                {
                    self.now_instant = Instant::now();
                    self.stopwatch.reset();
                    self.persist_now();
                }
                Task::none()
            }
        }
    }

    fn show_toast(&mut self, kind: ToastKind, message: impl Into<String>) {
        self.toast = Some(Toast {
            kind,
            message: message.into(),
            expires_at: Instant::now() + TOAST_TTL,
        });
    }

    fn snapshot_persisted_state(&self, now_instant: Instant, now_unix_ms: i64) -> PersistedState {
        PersistedState {
            schema_version: SCHEMA_VERSION,
            revision: self.state_revision,
            last_evaluated_unix_ms: Some(now_unix_ms),
            use_24h: self.use_24h,
            sound_enabled: self.sound_enabled,
            active_tab: self.active_tab,
            window_size: Some((self.window_size.width, self.window_size.height)),
            world_zones: self.world.to_saved(),
            alarms: self.alarms.to_saved(),
            ringing_alarms: self.alarms.ringing_to_saved(),
            stopwatch: self.stopwatch.to_saved_at(now_instant, now_unix_ms),
            timers: self.timers.to_saved_at(now_instant, now_unix_ms),
            completed_notices: self.timers.notices_to_saved(),
        }
    }

    fn persist_now(&mut self) {
        let now_instant = Instant::now();
        let now_unix_ms = storage::current_unix_ms();
        self.state_revision = self.state_revision.saturating_add(1);
        let state = self.snapshot_persisted_state(now_instant, now_unix_ms);
        if let Err(err) = storage::save_state(&self.data_dir, &state) {
            eprintln!("Warning: {err}");
        }
        self.service_reconciler
            .request(storage::needs_background_service(&state));
    }

    fn shutdown_and_exit(&mut self) -> Task<Message> {
        self.alerts.stop_all_sound();
        self.alerts.shutdown();
        self.size_dirty_at = None;

        let now_instant = Instant::now();
        let now_unix_ms = storage::current_unix_ms();
        self.state_revision = self.state_revision.saturating_add(1);
        let state = self.snapshot_persisted_state(now_instant, now_unix_ms);
        if let Err(err) = storage::save_state(&self.data_dir, &state) {
            eprintln!("Warning: {err}");
        }

        let needed = storage::needs_background_service(&state);
        self.service_reconciler.flush_and_shutdown(needed);

        window::latest().then(|id| match id {
            Some(id) => window::close(id).chain(iced::exit()),
            None => iced::exit(),
        })
    }
}

fn focus_window_task() -> Task<Message> {
    window::latest().then(|id| id.map_or_else(Task::none, window::gain_focus))
}

fn ipc_stream() -> Pin<Box<dyn iced_futures::futures::Stream<Item = Message> + Send>> {
    use iced_futures::futures::StreamExt;
    match crate::take_ipc_receiver() {
        Some(rx) => Box::pin(rx.map(Message::Ipc)),
        None => Box::pin(iced_futures::futures::stream::pending()),
    }
}

fn theme_poll_stream() -> impl iced_futures::futures::Stream<Item = Message> + Send + 'static {
    iced_futures::futures::stream::unfold((), |()| async move {
        futures_timer::Delay::new(THEME_POLL_INTERVAL).await;
        Some((Message::ThemeTick, ()))
    })
}

fn clock_tick_stream(
    high_freq: &bool,
) -> Pin<Box<dyn iced_futures::futures::Stream<Item = Message> + Send>> {
    let fast = *high_freq;
    Box::pin(iced_futures::futures::stream::unfold(
        fast,
        |fast| async move {
            let delay = if fast {
                HIGH_FREQ_TICK
            } else {
                let subsec_ms = (Local::now().timestamp_subsec_millis() % 1000) as u64;
                let wait_ms = 1000u64.saturating_sub(subsec_ms).clamp(20, 1000);
                Duration::from_millis(wait_ms)
            };
            futures_timer::Delay::new(delay).await;
            Some((Message::Tick, fast))
        },
    ))
}

fn handle_runtime_event(
    runtime_event: Event,
    status: event::Status,
    _window_id: window::Id,
) -> Option<Message> {
    match runtime_event {
        Event::Window(window::Event::CloseRequested) => Some(Message::CloseRequested),
        Event::Window(window::Event::Resized(size)) => Some(Message::WindowResized(size)),
        Event::Keyboard(keyboard::Event::KeyPressed { key, modifiers, .. }) => {
            if modifiers.control() && !modifiers.alt() && !modifiers.logo() {
                if let keyboard::Key::Character(ref ch) = key {
                    return match ch.as_str() {
                        "1" => Some(Message::Shortcut(Shortcut::Tab(ClockTab::World))),
                        "2" => Some(Message::Shortcut(Shortcut::Tab(ClockTab::Alarms))),
                        "3" => Some(Message::Shortcut(Shortcut::Tab(ClockTab::Stopwatch))),
                        "4" => Some(Message::Shortcut(Shortcut::Tab(ClockTab::Timers))),
                        "n" | "N" => Some(Message::Shortcut(Shortcut::New)),
                        "q" | "Q" | "w" | "W" => Some(Message::Shortcut(Shortcut::Quit)),
                        _ => None,
                    };
                }
                return None;
            }

            if key == keyboard::Key::Named(keyboard::key::Named::Escape) {
                return Some(Message::Shortcut(Shortcut::Escape));
            }

            // Unmodified shortcuts only fire when no focused widget (e.g., text_input) claimed the key.
            if status == event::Status::Ignored
                && !modifiers.control()
                && !modifiers.alt()
                && !modifiers.logo()
            {
                match key {
                    keyboard::Key::Named(keyboard::key::Named::Space) => {
                        return Some(Message::Shortcut(Shortcut::Space));
                    }
                    keyboard::Key::Character(ref ch) => {
                        if ch.eq_ignore_ascii_case("l") {
                            return Some(Message::Shortcut(Shortcut::Lap));
                        }
                        if ch.eq_ignore_ascii_case("r") {
                            return Some(Message::Shortcut(Shortcut::Reset));
                        }
                    }
                    _ => {}
                }
            }
            None
        }
        _ => None,
    }
}
