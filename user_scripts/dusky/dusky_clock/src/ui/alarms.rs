//! Alarms tab: compact next-alarm status bar, clickable recurring & one-shot
//! alarm cards, snooze & missed cues, warm empty state, and modal create/edit
//! dialog with snooze presets, sound preview, and duplicate-time warning.

use crate::icons::render_icon;
use crate::model::alarm::{Alarm, SNOOZE_PRESETS, WEEKDAY_LETTER, WEEKDAY_SHORT};
use crate::model::format_clock_parts;
use crate::theme::{contrasting_fg, mix};
use crate::ui::app::ClockApp;
use crate::ui::{COMPACT_WIDTH, Element, Message, style};
use iced_core::alignment::{Horizontal, Vertical};
use iced_core::{Alignment, Length, Padding};
use iced_widget::{
    Column, Row, Stack, button, container, mouse_area, opaque, scrollable, text, text_input,
    tooltip,
};

pub fn view(app: &ClockApp) -> Element<'_, Message> {
    let theme = app.theme;
    let compact = app.window_size.width < COMPACT_WIDTH;

    let active_count = app.alarms.active_count();
    let count_label = match active_count {
        0 => "No active alarms".to_string(),
        1 => "1 active alarm".to_string(),
        n => format!("{n} active alarms"),
    };

    let next_summary = app.alarms.next_active_summary(app.now_local);
    let mut status_row = Row::new()
        .spacing(8)
        .align_y(Alignment::Center)
        .push(
            text(count_label)
                .size(14)
                .font(style::bold_font())
                .color(theme.fg),
        );

    if let Some(next_text) = next_summary {
        status_row = status_row.push(style::badge_pill(
            next_text,
            mix(theme.card_bg, theme.accent, 0.16),
            theme.accent,
        ));
    }

    let hint_text = if app.alarms.alarms.is_empty() {
        "Schedule one-shot or recurring weekday alarms"
    } else {
        "Click an alarm to edit time, repeat days, or snooze"
    };

    let new_btn = style::tooltip(
        theme,
        button(
            Row::new()
                .spacing(6)
                .align_y(Alignment::Center)
                .push(render_icon("plus", 14.0, contrasting_fg(theme.accent)))
                .push(text("New Alarm").size(13).font(style::bold_font())),
        )
        .padding(Padding::from([8, 12]))
        .style(style::primary_button(theme))
        .on_press(Message::OpenNewAlarm),
        "Create a new alarm (Ctrl+N)",
        tooltip::Position::Bottom,
    );

    let toolbar = Row::new()
        .spacing(10)
        .align_y(Alignment::Center)
        .push(
            Column::new()
                .spacing(3)
                .push(status_row)
                .push(text(hint_text).size(12).color(theme.fg_muted)),
        )
        .push(style::h_spacer(Length::Fill))
        .push(new_btn);

    let mut body = Column::new()
        .spacing(12)
        .width(Length::Fill)
        .push(toolbar);

    if app.alarms.alarms.is_empty() {
        body = body.push(empty_state(app));
    } else {
        let mut cards = Column::new().spacing(8).width(Length::Fill);
        for alarm in &app.alarms.alarms {
            cards = cards.push(alarm_card(app, alarm, compact));
        }
        body = body.push(cards);
    }

    scrollable(style::centered_page(body, Padding::from([14, 16])))
        .width(Length::Fill)
        .height(Length::Fill)
        .style(style::clean_scrollable(theme))
        .into()
}

fn alarm_card<'a>(app: &'a ClockApp, alarm: &'a Alarm, compact: bool) -> Element<'a, Message> {
    let theme = app.theme;
    let is_snoozed = alarm.snoozed_until.is_some();
    let is_active = alarm.enabled || is_snoozed;
    let (time_digits, meridiem) = format_clock_parts(alarm.hour, alarm.minute, None, app.use_24h);

    let time_color = if is_active {
        theme.fg
    } else {
        theme.muted_fg()
    };

    let mut time_row = Row::new().spacing(4).align_y(Alignment::End).push(
        text(time_digits)
            .size(if compact { 24 } else { 28 })
            .font(style::mono_bold_font())
            .color(time_color),
    );
    if let Some(m) = meridiem {
        time_row = time_row.push(
            container(
                text(m)
                    .size(12)
                    .font(style::bold_font())
                    .color(if is_active {
                        theme.accent
                    } else {
                        theme.muted_fg()
                    }),
            )
            .padding(Padding {
                top: 0.0,
                right: 0.0,
                bottom: 3.0,
                left: 2.0,
            }),
        );
    }

    let mut detail_row = Row::new().spacing(8).align_y(Alignment::Center).push(
        text(alarm.display_label().to_string())
            .size(13)
            .font(style::bold_font())
            .color(if is_active {
                theme.fg
            } else {
                theme.fg_muted
            }),
    );

    if alarm.missed {
        detail_row = detail_row.push(style::badge_pill(
            "Missed",
            mix(theme.card_bg, theme.danger, 0.24),
            theme.danger,
        ));
    }

    if let Some(eta) = alarm.next_trigger_summary(app.now_local) {
        let (bg, fg) = if is_snoozed {
            (mix(theme.card_bg, theme.tertiary, 0.22), theme.tertiary)
        } else {
            (mix(theme.card_bg, theme.accent, 0.16), theme.accent)
        };
        detail_row = detail_row.push(style::badge_pill(eta, bg, fg));
    }

    let schedule_row: Element<'a, Message> = if alarm.is_one_shot() {
        Row::new()
            .spacing(6)
            .align_y(Alignment::Center)
            .push(style::badge_pill(
                "Once",
                mix(theme.card_bg, theme.fg, 0.08),
                theme.fg_muted,
            ))
            .push(render_icon(
                if alarm.sound_enabled {
                    "volume_on"
                } else {
                    "volume_off"
                },
                12.0,
                theme.muted_fg(),
            ))
            .push(
                text(format!("Snooze {}m", alarm.snooze_minutes))
                    .size(11)
                    .color(theme.muted_fg()),
            )
            .into()
    } else {
        let mut chips = Row::new().spacing(4).align_y(Alignment::Center);
        for (idx, &letter) in WEEKDAY_LETTER.iter().enumerate() {
            let on = alarm.days[idx];
            let bg = if on {
                if is_active {
                    mix(theme.card_bg, theme.accent, 0.24)
                } else {
                    mix(theme.card_bg, theme.fg, 0.12)
                }
            } else {
                mix(theme.card_bg, theme.fg, 0.04)
            };
            let fg = if on {
                if is_active {
                    theme.accent
                } else {
                    theme.fg_muted
                }
            } else {
                theme.muted_fg()
            };
            chips = chips.push(
                container(text(letter).size(10).font(style::bold_font()).color(fg))
                    .width(Length::Fixed(20.0))
                    .height(Length::Fixed(20.0))
                    .align_x(Horizontal::Center)
                    .align_y(Vertical::Center)
                    .style(move |_| iced_widget::container::Style {
                        background: Some(iced_core::Background::Color(bg)),
                        border: iced_core::Border {
                            radius: 999.0.into(),
                            ..Default::default()
                        },
                        ..Default::default()
                    }),
            );
        }
        chips = chips
            .push(style::h_spacer(Length::Fixed(4.0)))
            .push(render_icon(
                if alarm.sound_enabled {
                    "volume_on"
                } else {
                    "volume_off"
                },
                12.0,
                theme.muted_fg(),
            ))
            .push(
                text(format!("{}m", alarm.snooze_minutes))
                    .size(11)
                    .color(theme.muted_fg()),
            );
        chips.into()
    };

    // Clickable card body sits as a sibling of the right-hand controls so there
    // are no nested buttons while still offering a crisp Pointer cursor & hover lift.
    let card_body = button(
        Column::new()
            .spacing(5)
            .width(Length::Fill)
            .push(time_row)
            .push(detail_row)
            .push(schedule_row),
    )
    .width(Length::Fill)
    .padding(Padding::from([6, 8]))
    .style(style::clickable_card_body(theme))
    .on_press(Message::OpenEditAlarm(alarm.id.clone()));

    let mut controls = Row::new().spacing(6).align_y(Alignment::Center);

    if is_snoozed {
        controls = controls.push(style::tooltip(
            theme,
            button(
                Row::new()
                    .spacing(4)
                    .align_y(Alignment::Center)
                    .push(render_icon("snooze", 12.0, theme.tertiary))
                    .push(text("Cancel").size(11).font(style::bold_font())),
            )
            .padding(Padding::from([5, 8]))
            .style(style::secondary_button(theme))
            .on_press(Message::CancelAlarmSnooze(alarm.id.clone())),
            "Cancel snooze",
            tooltip::Position::Top,
        ));
    }

    let del_btn = style::tooltip(
        theme,
        button(render_icon("trash", 14.0, theme.fg_muted))
            .padding(Padding::from([6, 6]))
            .style(style::close_button(theme))
            .on_press(Message::DeleteAlarm(alarm.id.clone())),
        "Delete alarm",
        tooltip::Position::Top,
    );

    let toggle_btn = style::tooltip(
        theme,
        button(
            text(if alarm.enabled { "ON" } else { "OFF" })
                .size(11)
                .font(style::bold_font()),
        )
        .padding(Padding::from([5, 11]))
        .style(style::switch_pill(theme, alarm.enabled))
        .on_press(Message::ToggleAlarmEnabled(alarm.id.clone())),
        if alarm.enabled {
            "Disable alarm"
        } else {
            "Enable alarm"
        },
        tooltip::Position::Top,
    );

    controls = controls.push(del_btn).push(toggle_btn);

    let controls_wrap = container(controls).padding(Padding {
        top: 0.0,
        right: 6.0,
        bottom: 0.0,
        left: 2.0,
    });

    let is_enabled = alarm.enabled;
    container(
        Row::new()
            .spacing(8)
            .align_y(Alignment::Center)
            .push(card_body)
            .push(controls_wrap),
    )
    .width(Length::Fill)
    .padding(Padding::from([6, 6]))
    .style(move |t| {
        if is_snoozed {
            style::accent_card(theme, 11.0)(t)
        } else if is_enabled {
            style::active_card(theme, 11.0)(t)
        } else {
            style::flat_card(theme, 11.0)(t)
        }
    })
    .into()
}

fn empty_state(app: &ClockApp) -> Element<'_, Message> {
    let theme = app.theme;
    let create_btn = button(
        Row::new()
            .spacing(6)
            .align_y(Alignment::Center)
            .push(render_icon("plus", 14.0, contrasting_fg(theme.accent)))
            .push(text("Create First Alarm").size(13).font(style::bold_font())),
    )
    .padding(Padding::from([8, 14]))
    .style(style::primary_button(theme))
    .on_press(Message::OpenNewAlarm);

    container(
        Column::new()
            .spacing(10)
            .align_x(Alignment::Center)
            .push(style::icon_medallion(theme, "bell", theme.accent))
            .push(
                text("No alarms scheduled")
                    .size(16)
                    .font(style::bold_font())
                    .color(theme.fg),
            )
            .push(
                text("Set one-shot or recurring weekday alarms with desktop notifications and snooze.")
                    .size(13)
                    .color(theme.fg_muted),
            )
            .push(style::v_spacer(Length::Fixed(4.0)))
            .push(create_btn),
    )
    .width(Length::Fill)
    .padding(Padding::from([30, 20]))
    .align_x(Horizontal::Center)
    .align_y(Vertical::Center)
    .style(style::flat_card(theme, 12.0))
    .into()
}

pub fn editor_modal(app: &ClockApp) -> Element<'_, Message> {
    let Some(editor) = &app.alarm_editor else {
        return style::v_spacer(Length::Shrink);
    };
    let theme = app.theme;
    let title = if editor.editing_id.is_some() {
        "Edit Alarm"
    } else {
        "New Alarm"
    };

    let header = Row::new()
        .spacing(8)
        .align_y(Alignment::Center)
        .push(render_icon("bell", 16.0, theme.accent))
        .push(text(title).size(15).font(style::bold_font()).color(theme.fg))
        .push(style::h_spacer(Length::Fill))
        .push(
            button(render_icon("close", 14.0, theme.fg_muted))
                .padding(Padding::from([5, 5]))
                .style(style::close_button(theme))
                .on_press(Message::CancelAlarmEditor),
        );

    // Time stepper + direct entry controls.
    let hour_col = Column::new()
        .spacing(4)
        .align_x(Alignment::Center)
        .push(
            button(render_icon("chevron_up", 14.0, theme.fg))
                .padding(Padding::from([4, 18]))
                .style(style::secondary_button(theme))
                .on_press(Message::AlarmStepHour(1)),
        )
        .push(
            text_input("HH", &editor.hour_input)
                .on_input(Message::AlarmHourChanged)
                .on_submit(Message::SaveAlarm)
                .padding(Padding::from([8, 10]))
                .size(24)
                .font(style::mono_bold_font())
                .width(Length::Fixed(66.0))
                .align_x(Horizontal::Center)
                .style(style::text_input_style(theme)),
        )
        .push(
            button(render_icon("chevron_down", 14.0, theme.fg))
                .padding(Padding::from([4, 18]))
                .style(style::secondary_button(theme))
                .on_press(Message::AlarmStepHour(-1)),
        );

    let min_col = Column::new()
        .spacing(4)
        .align_x(Alignment::Center)
        .push(
            button(render_icon("chevron_up", 14.0, theme.fg))
                .padding(Padding::from([4, 18]))
                .style(style::secondary_button(theme))
                .on_press(Message::AlarmStepMinute(1)),
        )
        .push(
            text_input("MM", &editor.minute_input)
                .on_input(Message::AlarmMinuteChanged)
                .on_submit(Message::SaveAlarm)
                .padding(Padding::from([8, 10]))
                .size(24)
                .font(style::mono_bold_font())
                .width(Length::Fixed(66.0))
                .align_x(Horizontal::Center)
                .style(style::text_input_style(theme)),
        )
        .push(
            button(render_icon("chevron_down", 14.0, theme.fg))
                .padding(Padding::from([4, 18]))
                .style(style::secondary_button(theme))
                .on_press(Message::AlarmStepMinute(-1)),
        );

    let mut time_picker = Row::new()
        .spacing(10)
        .align_y(Alignment::Center)
        .push(hour_col)
        .push(
            text(":")
                .size(26)
                .font(style::mono_bold_font())
                .color(theme.fg_muted),
        )
        .push(min_col);

    if !app.use_24h {
        let am_pm_col = Column::new()
            .spacing(6)
            .push(
                button(text("AM").size(12).font(style::bold_font()))
                    .padding(Padding::from([7, 12]))
                    .style(style::toggle_chip(theme, !editor.is_pm))
                    .on_press(Message::AlarmSetPm(false)),
            )
            .push(
                button(text("PM").size(12).font(style::bold_font()))
                    .padding(Padding::from([7, 12]))
                    .style(style::toggle_chip(theme, editor.is_pm))
                    .on_press(Message::AlarmSetPm(true)),
            );
        time_picker = time_picker
            .push(style::h_spacer(Length::Fixed(4.0)))
            .push(am_pm_col);
    }

    let label_input = text_input("Alarm label (optional)", &editor.label)
        .on_input(Message::AlarmLabelChanged)
        .on_submit(Message::SaveAlarm)
        .padding(Padding::from([8, 10]))
        .size(13)
        .width(Length::Fill)
        .style(style::text_input_style(theme));

    // Weekday recurrence chips.
    let mut days_row = Row::new().spacing(5).align_y(Alignment::Center);
    for (idx, &day_name) in WEEKDAY_SHORT.iter().enumerate() {
        let selected = editor.days[idx];
        days_row = days_row.push(
            button(
                text(day_name)
                    .size(11)
                    .font(if selected {
                        style::bold_font()
                    } else {
                        style::regular_font()
                    })
                    .width(Length::Fill)
                    .align_x(Horizontal::Center),
            )
            .padding(Padding::from([6, 0]))
            .width(Length::Fill)
            .style(style::toggle_chip(theme, selected))
            .on_press(Message::AlarmToggleDay(idx)),
        );
    }

    let presets_row = Row::new()
        .spacing(6)
        .align_y(Alignment::Center)
        .push(
            button(text("Once").size(11))
                .padding(Padding::from([4, 8]))
                .style(style::toggle_chip(theme, editor.days == [false; 7]))
                .on_press(Message::AlarmSetPresetDays([false; 7])),
        )
        .push(
            button(text("Weekdays").size(11))
                .padding(Padding::from([4, 8]))
                .style(style::toggle_chip(
                    theme,
                    editor.days == [true, true, true, true, true, false, false],
                ))
                .on_press(Message::AlarmSetPresetDays([
                    true, true, true, true, true, false, false,
                ])),
        )
        .push(
            button(text("Weekends").size(11))
                .padding(Padding::from([4, 8]))
                .style(style::toggle_chip(
                    theme,
                    editor.days == [false, false, false, false, false, true, true],
                ))
                .on_press(Message::AlarmSetPresetDays([
                    false, false, false, false, false, true, true,
                ])),
        )
        .push(
            button(text("Every day").size(11))
                .padding(Padding::from([4, 8]))
                .style(style::toggle_chip(theme, editor.days == [true; 7]))
                .on_press(Message::AlarmSetPresetDays([true; 7])),
        );

    let repeat_hint = if editor.days.iter().all(|&d| !d) {
        "One-shot: disables automatically after ringing"
    } else {
        "Repeats on selected days"
    };

    // Snooze duration preset strip.
    let mut snooze_chips = Row::new().spacing(5).align_y(Alignment::Center);
    for &mins in SNOOZE_PRESETS {
        let selected = editor.snooze_minutes == mins;
        snooze_chips = snooze_chips.push(
            button(
                text(format!("{mins}m"))
                    .size(11)
                    .font(if selected {
                        style::mono_bold_font()
                    } else {
                        style::mono_font()
                    })
                    .width(Length::Fill)
                    .align_x(Horizontal::Center),
            )
            .padding(Padding::from([5, 0]))
            .width(Length::Fill)
            .style(style::toggle_chip(theme, selected))
            .on_press(Message::AlarmSetSnoozeMinutes(mins)),
        );
    }

    let snooze_section = Column::new()
        .spacing(6)
        .push(
            Row::new()
                .align_y(Alignment::Center)
                .push(
                    text("Snooze")
                        .size(12)
                        .font(style::bold_font())
                        .color(theme.fg_muted),
                )
                .push(style::h_spacer(Length::Fill))
                .push(
                    text(format!("{} minutes", editor.snooze_minutes))
                        .size(11)
                        .color(theme.muted_fg()),
                ),
        )
        .push(snooze_chips);

    let test_btn = style::tooltip(
        theme,
        button(
            Row::new()
                .spacing(4)
                .align_y(Alignment::Center)
                .push(render_icon(
                    "play",
                    10.0,
                    if editor.sound_enabled {
                        theme.accent
                    } else {
                        theme.muted_fg()
                    },
                ))
                .push(text("Test").size(11).font(style::bold_font())),
        )
        .padding(Padding::from([5, 9]))
        .style(style::secondary_button(theme))
        .on_press_maybe(editor.sound_enabled.then_some(Message::TestAlarmSound)),
        "Play a short preview chime",
        tooltip::Position::Top,
    );

    let sound_row = Row::new()
        .spacing(8)
        .align_y(Alignment::Center)
        .push(render_icon(
            if editor.sound_enabled {
                "volume_on"
            } else {
                "volume_off"
            },
            15.0,
            theme.fg_muted,
        ))
        .push(text("Alarm sound").size(13).color(theme.fg))
        .push(style::h_spacer(Length::Fill))
        .push(test_btn)
        .push(
            button(
                text(if editor.sound_enabled { "On" } else { "Silent" })
                    .size(12)
                    .font(style::bold_font()),
            )
            .padding(Padding::from([5, 11]))
            .style(style::switch_pill(theme, editor.sound_enabled))
            .on_press(Message::AlarmToggleSound),
        );

    let is_duplicate = editor
        .resolve_hour_minute(app.use_24h)
        .ok()
        .is_some_and(|(h, m)| {
            app.alarms
                .has_duplicate_time(h, m, editor.editing_id.as_deref())
        });

    let mut card_col = Column::new()
        .spacing(11)
        .push(header)
        .push(
            container(time_picker)
                .width(Length::Fill)
                .align_x(Horizontal::Center),
        )
        .push(label_input)
        .push(
            Column::new()
                .spacing(6)
                .push(
                    Row::new()
                        .align_y(Alignment::Center)
                        .push(
                            text("Repeat")
                                .size(12)
                                .font(style::bold_font())
                                .color(theme.fg_muted),
                        )
                        .push(style::h_spacer(Length::Fill))
                        .push(text(repeat_hint).size(11).color(theme.muted_fg())),
                )
                .push(days_row)
                .push(presets_row),
        )
        .push(snooze_section)
        .push(sound_row);

    if is_duplicate {
        card_col = card_col.push(
            container(
                Row::new()
                    .spacing(7)
                    .align_y(Alignment::Center)
                    .push(render_icon("warning", 14.0, theme.tertiary))
                    .push(
                        text("Another alarm is already set for this time")
                            .size(12)
                            .color(theme.fg),
                    ),
            )
            .width(Length::Fill)
            .padding(Padding::from([7, 10]))
            .style(style::warning_banner(theme)),
        );
    }

    if let Some(err) = &editor.error {
        card_col = card_col.push(
            container(text(err.clone()).size(12).color(theme.danger_fg))
                .width(Length::Fill)
                .padding(Padding::from([7, 10]))
                .style(style::error_banner(theme)),
        );
    }

    let mut footer = Row::new().spacing(8).align_y(Alignment::Center);

    if let Some(edit_id) = &editor.editing_id {
        footer = footer.push(
            button(
                Row::new()
                    .spacing(5)
                    .align_y(Alignment::Center)
                    .push(render_icon("trash", 13.0, theme.danger_fg))
                    .push(text("Delete").size(12).font(style::bold_font())),
            )
            .padding(Padding::from([7, 11]))
            .style(style::danger_button(theme))
            .on_press(Message::DeleteAlarm(edit_id.clone())),
        );
    }

    footer = footer
        .push(style::h_spacer(Length::Fill))
        .push(
            button(text("Cancel").size(13))
                .padding(Padding::from([7, 14]))
                .style(style::secondary_button(theme))
                .on_press(Message::CancelAlarmEditor),
        )
        .push(
            button(text("Save Alarm").size(13).font(style::bold_font()))
                .padding(Padding::from([7, 16]))
                .style(style::primary_button(theme))
                .on_press(Message::SaveAlarm),
        );

    card_col = card_col.push(footer);

    let modal_card = opaque(
        container(card_col)
            .width(Length::Fixed(384.0))
            .padding(Padding::from([16, 18]))
            .style(style::card_surface(theme, 14.0)),
    );

    let scrim = mouse_area(
        container(Row::new())
            .width(Length::Fill)
            .height(Length::Fill)
            .style(style::backdrop_scrim(theme)),
    )
    .on_press(Message::CancelAlarmEditor);

    Stack::new()
        .width(Length::Fill)
        .height(Length::Fill)
        .push(opaque(scrim))
        .push(
            container(modal_card)
                .width(Length::Fill)
                .height(Length::Fill)
                .padding(16)
                .align_x(Horizontal::Center)
                .align_y(Vertical::Center),
        )
        .into()
}
