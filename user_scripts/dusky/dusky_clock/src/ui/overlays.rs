//! In-app alert banners, transient toasts, and ringing alarm modal overlay.

use crate::icons::render_icon;
use crate::model::format_clock_time;
use crate::model::timer::format_duration_compact;
use crate::theme::{contrasting_fg, mix};
use crate::ui::app::ClockApp;
use crate::ui::{Element, Message, ToastKind, style};
use iced_core::alignment::{Horizontal, Vertical};
use iced_core::{Alignment, Length, Padding};
use iced_widget::{Column, Row, Stack, button, container, opaque, text};

pub fn timer_completion_banner(app: &ClockApp) -> Element<'_, Message> {
    let Some(notice) = app.timers.completed_notices.first() else {
        return style::v_spacer(Length::Shrink);
    };
    let theme = app.theme;
    let remaining_count = app.timers.completed_notices.len().saturating_sub(1);

    let mut summary = format!(
        "{} ({}) finished",
        notice.label,
        format_duration_compact(notice.initial_secs)
    );
    if remaining_count > 0 {
        summary.push_str(&format!(" · +{remaining_count} more"));
    }

    let mut actions = Row::new()
        .spacing(6)
        .align_y(Alignment::Center)
        .push(
            button(
                Row::new()
                    .spacing(4)
                    .align_y(Alignment::Center)
                    .push(render_icon("reset", 12.0, contrasting_fg(theme.accent)))
                    .push(text("Restart").size(12).font(style::bold_font())),
            )
            .padding(Padding::from([5, 10]))
            .style(style::primary_button(theme))
            .on_press(Message::TimerRestart(notice.timer_id.clone())),
        )
        .push(
            button(text("Dismiss").size(12).font(style::bold_font()))
                .padding(Padding::from([5, 10]))
                .style(style::secondary_button(theme))
                .on_press(Message::DismissTimerNotice(notice.timer_id.clone())),
        );

    if remaining_count > 0 {
        actions = actions.push(
            button(text("Dismiss All").size(12))
                .padding(Padding::from([5, 9]))
                .style(style::secondary_button(theme))
                .on_press(Message::DismissAllTimerNotices),
        );
    }

    let banner = container(
        Row::new()
            .spacing(10)
            .align_y(Alignment::Center)
            .push(render_icon("check", 16.0, theme.profiles[0]))
            .push(
                text(summary)
                    .size(13)
                    .font(style::bold_font())
                    .color(theme.fg),
            )
            .push(style::h_spacer(Length::Fill))
            .push(actions),
    )
    .width(Length::Fill)
    .padding(Padding::from([8, 12]))
    .style(style::completion_banner(theme));

    style::centered_page(
        banner,
        Padding {
            top: 8.0,
            right: 16.0,
            bottom: 0.0,
            left: 16.0,
        },
    )
}

pub fn toast_overlay(app: &ClockApp) -> Element<'_, Message> {
    let Some(toast) = &app.toast else {
        return style::v_spacer(Length::Shrink);
    };
    let theme = app.theme;

    let (icon_name, icon_color) = match toast.kind {
        ToastKind::Info => ("info", theme.accent),
        ToastKind::Success => ("check", theme.profiles[0]),
        ToastKind::Warning => ("warning", theme.tertiary),
        ToastKind::Error => ("warning", theme.danger),
    };

    let card = container(
        Row::new()
            .spacing(8)
            .align_y(Alignment::Center)
            .push(render_icon(icon_name, 14.0, icon_color))
            .push(text(toast.message.clone()).size(12).color(theme.fg))
            .push(
                button(render_icon("close", 12.0, theme.fg_muted))
                    .padding(Padding::from([3, 4]))
                    .style(style::icon_button(theme, false))
                    .on_press(Message::DismissToast),
            ),
    )
    .padding(Padding::from([8, 12]))
    .style(style::toast_card(theme, toast.kind));

    container(card)
        .width(Length::Fill)
        .height(Length::Fill)
        .padding(Padding::from([16, 18]))
        .align_x(Horizontal::Right)
        .align_y(Vertical::Bottom)
        .into()
}

pub fn ringing_alarm_overlay(app: &ClockApp) -> Element<'_, Message> {
    let Some(current) = app.alarms.ringing.first() else {
        return style::v_spacer(Length::Shrink);
    };
    let theme = app.theme;
    let total_ringing = app.alarms.ringing.len();
    let time_str = format_clock_time(current.hour, current.minute, None, app.use_24h);

    let mut header_badges =
        Row::new()
            .spacing(8)
            .align_y(Alignment::Center)
            .push(style::badge_pill(
                if current.is_snooze_followup {
                    "Snoozed Alarm"
                } else {
                    "Alarm Ringing"
                },
                mix(theme.card_bg, theme.tertiary, 0.24),
                theme.tertiary,
            ));

    if total_ringing > 1 {
        header_badges = header_badges.push(style::badge_pill(
            format!("1 of {total_ringing}"),
            mix(theme.card_bg, theme.accent, 0.22),
            theme.accent,
        ));
    }

    let snooze_btn = button(
        Row::new()
            .spacing(6)
            .align_y(Alignment::Center)
            .push(render_icon("snooze", 14.0, theme.fg))
            .push(
                text(format!("Snooze (+{}m)", current.snooze_minutes))
                    .size(13)
                    .font(style::bold_font()),
            ),
    )
    .padding(Padding::from([9, 16]))
    .style(style::secondary_button(theme))
    .on_press(Message::SnoozeCurrentAlarm);

    let dismiss_btn = button(
        Row::new()
            .spacing(6)
            .align_y(Alignment::Center)
            .push(render_icon("check", 14.0, contrasting_fg(theme.accent)))
            .push(text("Dismiss").size(13).font(style::bold_font())),
    )
    .padding(Padding::from([9, 20]))
    .style(style::primary_button(theme))
    .on_press(Message::DismissCurrentAlarm);

    let actions = Row::new()
        .spacing(10)
        .align_y(Alignment::Center)
        .push(snooze_btn)
        .push(dismiss_btn);

    let mut card_col = Column::new()
        .spacing(12)
        .align_x(Alignment::Center)
        .push(style::icon_medallion(theme, "bell", theme.tertiary))
        .push(header_badges)
        .push(
            text(time_str)
                .size(38)
                .font(style::mono_bold_font())
                .color(theme.fg),
        )
        .push(
            text(current.label.clone())
                .size(16)
                .font(style::bold_font())
                .color(theme.fg),
        )
        .push(style::v_spacer(Length::Fixed(4.0)))
        .push(actions);

    if total_ringing > 1 {
        card_col = card_col.push(
            button(
                text(format!("Dismiss All ({total_ringing})"))
                    .size(12)
                    .font(style::bold_font()),
            )
            .padding(Padding::from([6, 12]))
            .style(style::danger_button(theme))
            .on_press(Message::DismissAllAlarms),
        );
    }

    let card = opaque(
        container(card_col)
            .width(Length::Fixed(356.0))
            .padding(Padding::from([22, 22]))
            .align_x(Horizontal::Center)
            .style(style::ringing_card(theme, 16.0)),
    );

    let scrim = opaque(
        container(Row::new())
            .width(Length::Fill)
            .height(Length::Fill)
            .style(style::backdrop_scrim(theme)),
    );

    Stack::new()
        .width(Length::Fill)
        .height(Length::Fill)
        .push(scrim)
        .push(
            container(card)
                .width(Length::Fill)
                .height(Length::Fill)
                .padding(16)
                .align_x(Horizontal::Center)
                .align_y(Vertical::Center),
        )
        .into()
}
