//! Timers tab: quick presets (`1m`, `5m`, `10m`, `15m`), custom `HH:MM:SS` creator,
//! concurrent multi-timer cards with zero-allocation quad progress bars, and warm empty state.

use crate::icons::render_icon;
use crate::model::timer::{
    CountdownTimer, QUICK_PRESETS, format_countdown, format_duration_compact,
};
use crate::theme::{contrasting_fg, mix};
use crate::ui::app::ClockApp;
use crate::ui::{COMPACT_WIDTH, Element, Message, style};
use iced_core::alignment::{Horizontal, Vertical};
use iced_core::{Alignment, Length, Padding};
use iced_widget::{Column, Row, button, container, scrollable, text, text_input, tooltip};

pub fn view(app: &ClockApp) -> Element<'_, Message> {
    let theme = app.theme;
    let compact = app.window_size.width < COMPACT_WIDTH;

    let mut content = Column::new()
        .spacing(12)
        .width(Length::Fill)
        .push(creator_card(app, compact));

    if app.timers.timers.is_empty() {
        content = content.push(empty_state(app));
    } else {
        let mut cards = Column::new().spacing(10).width(Length::Fill);
        for timer in &app.timers.timers {
            cards = cards.push(timer_card(app, timer, compact));
        }
        content = content.push(cards);
    }

    scrollable(
        container(content)
            .width(Length::Fill)
            .padding(Padding::from([14, 16])),
    )
    .width(Length::Fill)
    .height(Length::Fill)
    .style(style::clean_scrollable(theme))
    .into()
}

fn creator_card(app: &ClockApp, compact: bool) -> Element<'_, Message> {
    let theme = app.theme;
    let draft = &app.timer_draft;

    // Quick preset buttons.
    let mut presets = Row::new().spacing(6).align_y(Alignment::Center).push(
        text("Quick:")
            .size(12)
            .font(style::bold_font())
            .color(theme.fg_muted),
    );
    for &(label, secs) in QUICK_PRESETS {
        presets = presets.push(
            button(
                Row::new()
                    .spacing(4)
                    .align_y(Alignment::Center)
                    .push(render_icon("play", 10.0, theme.accent))
                    .push(text(label).size(12).font(style::mono_bold_font())),
            )
            .padding(Padding::from([5, 10]))
            .style(style::secondary_button(theme))
            .on_press(Message::TimerPresetStart(secs)),
        );
    }

    let h_input = text_input("00", &draft.hours)
        .on_input(Message::TimerDraftHoursChanged)
        .on_submit(Message::TimerCreateCustom)
        .padding(Padding::from([6, 6]))
        .size(15)
        .font(style::mono_bold_font())
        .width(Length::Fixed(46.0))
        .align_x(Horizontal::Center)
        .style(style::text_input_style(theme));

    let m_input = text_input("05", &draft.minutes)
        .on_input(Message::TimerDraftMinutesChanged)
        .on_submit(Message::TimerCreateCustom)
        .padding(Padding::from([6, 6]))
        .size(15)
        .font(style::mono_bold_font())
        .width(Length::Fixed(46.0))
        .align_x(Horizontal::Center)
        .style(style::text_input_style(theme));

    let s_input = text_input("00", &draft.seconds)
        .on_input(Message::TimerDraftSecondsChanged)
        .on_submit(Message::TimerCreateCustom)
        .padding(Padding::from([6, 6]))
        .size(15)
        .font(style::mono_bold_font())
        .width(Length::Fixed(46.0))
        .align_x(Horizontal::Center)
        .style(style::text_input_style(theme));

    let hms_group = Row::new()
        .spacing(4)
        .align_y(Alignment::Center)
        .push(h_input)
        .push(text(":").size(15).font(style::mono_bold_font()).color(theme.muted_fg()))
        .push(m_input)
        .push(text(":").size(15).font(style::mono_bold_font()).color(theme.muted_fg()))
        .push(s_input);

    let label_input = text_input("Label (optional)", &draft.label)
        .on_input(Message::TimerDraftLabelChanged)
        .on_submit(Message::TimerCreateCustom)
        .padding(Padding::from([7, 10]))
        .size(13)
        .width(Length::Fill)
        .style(style::text_input_style(theme));

    let start_btn = button(
        Row::new()
            .spacing(6)
            .align_y(Alignment::Center)
            .push(render_icon("plus", 13.0, contrasting_fg(theme.accent)))
            .push(text("Start Timer").size(13).font(style::bold_font())),
    )
    .padding(Padding::from([7, 13]))
    .style(style::primary_button(theme))
    .on_press(Message::TimerCreateCustom);

    let custom_section: Element<'_, Message> = if compact {
        Column::new()
            .spacing(8)
            .push(
                Row::new()
                    .spacing(8)
                    .align_y(Alignment::Center)
                    .push(hms_group)
                    .push(style::h_spacer(Length::Fill))
                    .push(start_btn),
            )
            .push(label_input)
            .into()
    } else {
        Row::new()
            .spacing(10)
            .align_y(Alignment::Center)
            .push(hms_group)
            .push(label_input)
            .push(start_btn)
            .into()
    };

    let mut card = Column::new()
        .spacing(10)
        .push(presets)
        .push(
            container(Row::new())
                .width(Length::Fill)
                .height(Length::Fixed(1.0))
                .style(style::hairline_rule(theme)),
        )
        .push(custom_section);

    if let Some(err) = &draft.error {
        card = card.push(
            container(text(err.clone()).size(12).color(theme.danger_fg))
                .width(Length::Fill)
                .padding(Padding::from([6, 10]))
                .style(style::error_banner(theme)),
        );
    }

    container(card)
        .width(Length::Fill)
        .padding(Padding::from([12, 14]))
        .style(style::flat_card(theme, 12.0))
        .into()
}

fn timer_card<'a>(
    app: &'a ClockApp,
    timer: &'a CountdownTimer,
    compact: bool,
) -> Element<'a, Message> {
    let theme = app.theme;
    let remaining = timer.remaining_at(app.now_instant);
    let permille = timer.progress_permille_at(app.now_instant);
    let running = timer.is_running();
    let paused = timer.is_paused();
    let completed = timer.is_completed();

    let (status_label, status_bg, status_fg) = if completed {
        (
            "Done",
            mix(theme.card_bg, theme.profiles[0], 0.24),
            theme.profiles[0],
        )
    } else if running {
        (
            "Running",
            mix(theme.card_bg, theme.accent, 0.22),
            theme.accent,
        )
    } else if paused {
        (
            "Paused",
            mix(theme.card_bg, theme.tertiary, 0.22),
            theme.tertiary,
        )
    } else {
        (
            "Ready",
            mix(theme.card_bg, theme.fg, 0.08),
            theme.fg_muted,
        )
    };

    let title_row = Row::new()
        .spacing(8)
        .align_y(Alignment::Center)
        .push(
            text(timer.display_label())
                .size(14)
                .font(style::bold_font())
                .color(theme.fg),
        )
        .push(style::badge_pill(status_label, status_bg, status_fg))
        .push(
            text(format_duration_compact(timer.initial_duration.as_secs()))
                .size(11)
                .font(style::mono_font())
                .color(theme.muted_fg()),
        );

    let countdown = text(format_countdown(remaining, running))
        .size(if compact { 22 } else { 26 })
        .font(style::mono_bold_font())
        .color(if completed {
            theme.profiles[0]
        } else {
            theme.fg
        });

    let top_row = Row::new()
        .spacing(10)
        .align_y(Alignment::Center)
        .push(title_row)
        .push(style::h_spacer(Length::Fill))
        .push(countdown);

    let bar = style::progress_bar(theme, permille, completed, 8.0);

    let primary_action = if completed {
        button(
            Row::new()
                .spacing(5)
                .align_y(Alignment::Center)
                .push(render_icon("reset", 13.0, contrasting_fg(theme.accent)))
                .push(text("Restart").size(12).font(style::bold_font())),
        )
        .padding(Padding::from([6, 12]))
        .style(style::primary_button(theme))
        .on_press(Message::TimerRestart(timer.id.clone()))
    } else {
        let (icon, label) = if running {
            ("pause", "Pause")
        } else if paused {
            ("play", "Resume")
        } else {
            ("play", "Start")
        };
        button(
            Row::new()
                .spacing(5)
                .align_y(Alignment::Center)
                .push(render_icon(icon, 12.0, contrasting_fg(theme.accent)))
                .push(text(label).size(12).font(style::bold_font())),
        )
        .padding(Padding::from([6, 12]))
        .style(style::primary_button(theme))
        .on_press(Message::TimerToggle(timer.id.clone()))
    };

    let reset_btn = button(
        Row::new()
            .spacing(5)
            .align_y(Alignment::Center)
            .push(render_icon("reset", 13.0, theme.fg))
            .push(text("Reset").size(12)),
    )
    .padding(Padding::from([6, 10]))
    .style(style::secondary_button(theme))
    .on_press(Message::TimerReset(timer.id.clone()));

    let sound_btn = style::tooltip(
        theme,
        button(render_icon(
            if timer.sound_enabled {
                "volume_on"
            } else {
                "volume_off"
            },
            14.0,
            if timer.sound_enabled {
                theme.fg_muted
            } else {
                theme.muted_fg()
            },
        ))
        .padding(Padding::from([6, 6]))
        .style(style::icon_button(theme, !timer.sound_enabled))
        .on_press(Message::TimerToggleSound(timer.id.clone())),
        if timer.sound_enabled {
            "Mute completion chime for this timer"
        } else {
            "Enable completion chime for this timer"
        },
        tooltip::Position::Top,
    );

    let delete_btn = style::tooltip(
        theme,
        button(render_icon("trash", 14.0, theme.fg_muted))
            .padding(Padding::from([6, 6]))
            .style(style::close_button(theme))
            .on_press(Message::TimerDelete(timer.id.clone())),
        "Delete timer",
        tooltip::Position::Top,
    );

    let controls = Row::new()
        .spacing(8)
        .align_y(Alignment::Center)
        .push(primary_action)
        .push(reset_btn)
        .push(style::h_spacer(Length::Fill))
        .push(sound_btn)
        .push(delete_btn);

    let card_style = if completed {
        container(
            Column::new()
                .spacing(10)
                .push(top_row)
                .push(bar)
                .push(controls),
        )
        .width(Length::Fill)
        .padding(Padding::from([12, 14]))
        .style(style::completed_card(theme, 11.0))
    } else if running {
        container(
            Column::new()
                .spacing(10)
                .push(top_row)
                .push(bar)
                .push(controls),
        )
        .width(Length::Fill)
        .padding(Padding::from([12, 14]))
        .style(style::accent_card(theme, 11.0))
    } else {
        container(
            Column::new()
                .spacing(10)
                .push(top_row)
                .push(bar)
                .push(controls),
        )
        .width(Length::Fill)
        .padding(Padding::from([12, 14]))
        .style(style::flat_card(theme, 11.0))
    };

    card_style.into()
}

fn empty_state(app: &ClockApp) -> Element<'_, Message> {
    let theme = app.theme;

    container(
        Column::new()
            .spacing(8)
            .align_x(Alignment::Center)
            .push(render_icon("timer", 34.0, theme.accent))
            .push(
                text("No timers running")
                    .size(16)
                    .font(style::bold_font())
                    .color(theme.fg),
            )
            .push(
                text("Click a quick preset (1m, 5m, 10m, 15m) or enter a custom HH:MM:SS duration above.")
                    .size(13)
                    .color(theme.fg_muted),
            ),
    )
    .width(Length::Fill)
    .padding(Padding::from([28, 20]))
    .align_x(Horizontal::Center)
    .align_y(Vertical::Center)
    .style(style::flat_card(theme, 12.0))
    .into()
}
