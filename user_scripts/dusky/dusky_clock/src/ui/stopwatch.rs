//! Stopwatch tab: high-precision monotonic monospace display, Start/Pause/Lap/Reset
//! controls with keyboard shortcut hints, active accent hero state, and scrollable
//! lap table with fastest/slowest highlights.

use crate::icons::render_icon;
use crate::model::stopwatch::{format_lap_duration, format_stopwatch_parts};
use crate::theme::{contrasting_fg, mix};
use crate::ui::app::ClockApp;
use crate::ui::{COMPACT_WIDTH, Element, Message, style};
use iced_core::alignment::Horizontal;
use iced_core::{Alignment, Length, Padding};
use iced_widget::{Column, Row, button, container, scrollable, text, tooltip};

pub fn view(app: &ClockApp) -> Element<'_, Message> {
    let theme = app.theme;
    let compact = app.window_size.width < COMPACT_WIDTH;

    let elapsed = app.stopwatch.elapsed_at(app.now_instant);
    let (main_digits, centis) = format_stopwatch_parts(elapsed);

    let running = app.stopwatch.is_running();
    let paused = app.stopwatch.is_paused();
    let idle = app.stopwatch.is_idle();

    let status_text = if running {
        "Running"
    } else if paused {
        "Paused"
    } else {
        "Ready"
    };
    let status_color = if running {
        theme.profiles[0]
    } else if paused {
        theme.tertiary
    } else {
        theme.muted_fg()
    };

    let digits_row = Row::new()
        .spacing(2)
        .align_y(Alignment::End)
        .push(
            text(main_digits)
                .size(if compact { 44 } else { 56 })
                .font(style::mono_bold_font())
                .color(theme.fg),
        )
        .push(
            container(
                text(centis)
                    .size(if compact { 24 } else { 30 })
                    .font(style::mono_font())
                    .color(if running {
                        theme.accent
                    } else {
                        theme.fg_muted
                    }),
            )
            .padding(Padding {
                top: 0.0,
                right: 0.0,
                bottom: 5.0,
                left: 1.0,
            }),
        );

    let mut hero_col = Column::new()
        .spacing(6)
        .align_x(Alignment::Center)
        .push(
            Row::new()
                .spacing(6)
                .align_y(Alignment::Center)
                .push(style::dot_indicator(status_color, 7.0))
                .push(
                    text(status_text)
                        .size(12)
                        .font(style::bold_font())
                        .color(status_color),
                ),
        )
        .push(digits_row);

    if !app.stopwatch.laps().is_empty() {
        let current_lap =
            format_lap_duration(app.stopwatch.current_lap_elapsed_at(app.now_instant));
        hero_col = hero_col.push(
            text(format!(
                "Current lap #{} · {current_lap}",
                app.stopwatch.laps().len() + 1
            ))
            .size(12)
            .font(style::mono_font())
            .color(theme.fg_muted),
        );
    }

    // Primary / Secondary controls.
    let (toggle_icon, toggle_label) = if running {
        ("pause", "Pause")
    } else if paused {
        ("play", "Resume")
    } else {
        ("play", "Start")
    };

    let toggle_btn = style::tooltip(
        theme,
        button(
            Row::new()
                .spacing(7)
                .align_y(Alignment::Center)
                .push(render_icon(toggle_icon, 14.0, contrasting_fg(theme.accent)))
                .push(text(toggle_label).size(14).font(style::bold_font())),
        )
        .padding(Padding::from([10, 22]))
        .style(style::primary_button(theme))
        .on_press(Message::StopwatchToggle),
        "Start or pause stopwatch (Space)",
        tooltip::Position::Bottom,
    );

    let lap_btn_raw = button(
        Row::new()
            .spacing(6)
            .align_y(Alignment::Center)
            .push(render_icon(
                "lap",
                14.0,
                if running { theme.fg } else { theme.muted_fg() },
            ))
            .push(text("Lap").size(13).font(style::bold_font())),
    )
    .padding(Padding::from([10, 16]))
    .style(style::secondary_button(theme))
    .on_press_maybe(running.then_some(Message::StopwatchLap));

    let lap_btn: Element<'_, Message> = if running {
        style::tooltip(theme, lap_btn_raw, "Record lap split (L)", tooltip::Position::Bottom)
    } else {
        lap_btn_raw.into()
    };

    let reset_btn_raw = button(
        Row::new()
            .spacing(6)
            .align_y(Alignment::Center)
            .push(render_icon(
                "reset",
                14.0,
                if !idle { theme.fg } else { theme.muted_fg() },
            ))
            .push(text("Reset").size(13).font(style::bold_font())),
    )
    .padding(Padding::from([10, 16]))
    .style(style::secondary_button(theme))
    .on_press_maybe((!idle).then_some(Message::StopwatchReset));

    let reset_btn: Element<'_, Message> = if !idle {
        style::tooltip(
            theme,
            reset_btn_raw,
            "Reset stopwatch & clear laps (R)",
            tooltip::Position::Bottom,
        )
    } else {
        reset_btn_raw.into()
    };

    let controls_row = Row::new()
        .spacing(10)
        .align_y(Alignment::Center)
        .push(toggle_btn)
        .push(lap_btn)
        .push(reset_btn);

    let hero_card = container(
        Column::new()
            .spacing(16)
            .align_x(Alignment::Center)
            .push(hero_col)
            .push(controls_row)
            .push(
                text("Shortcuts: Space Start/Pause · L Lap · R Reset")
                    .size(11)
                    .color(theme.muted_fg()),
            ),
    )
    .width(Length::Fill)
    .padding(Padding::from([22, 18]))
    .align_x(Horizontal::Center)
    .style(move |t| {
        if running {
            style::accent_card(theme, 12.0)(t)
        } else {
            style::flat_card(theme, 12.0)(t)
        }
    });

    let mut page = Column::new()
        .spacing(12)
        .width(Length::Fill)
        .height(Length::Fill)
        .push(hero_card);

    let laps = app.stopwatch.laps();
    if laps.is_empty() {
        page = page.push(
            container(
                Column::new()
                    .spacing(8)
                    .align_x(Alignment::Center)
                    .push(style::icon_medallion(theme, "lap", theme.muted_fg()))
                    .push(
                        text("No laps recorded yet")
                            .size(13)
                            .font(style::bold_font())
                            .color(theme.fg_muted),
                    )
                    .push(
                        text("Start the stopwatch and press Lap (or L) to compare split times.")
                            .size(12)
                            .color(theme.muted_fg()),
                    ),
            )
            .width(Length::Fill)
            .padding(Padding::from([24, 16]))
            .align_x(Horizontal::Center)
            .style(style::flat_card(theme, 12.0)),
        );
    } else {
        page = page.push(laps_table(app));
    }

    style::centered_page_fill(page, Padding::from([14, 16]))
}

fn laps_table(app: &ClockApp) -> Element<'_, Message> {
    let theme = app.theme;
    let laps = app.stopwatch.laps();
    let (fastest_idx, slowest_idx) = app.stopwatch.fastest_and_slowest();

    let header_row = container(
        Row::new()
            .spacing(10)
            .align_y(Alignment::Center)
            .push(
                text("Lap")
                    .size(11)
                    .font(style::bold_font())
                    .color(theme.muted_fg())
                    .width(Length::FillPortion(3)),
            )
            .push(
                text("Split")
                    .size(11)
                    .font(style::bold_font())
                    .color(theme.muted_fg())
                    .width(Length::FillPortion(3))
                    .align_x(Horizontal::Right),
            )
            .push(
                text("Total")
                    .size(11)
                    .font(style::bold_font())
                    .color(theme.muted_fg())
                    .width(Length::FillPortion(3))
                    .align_x(Horizontal::Right),
            ),
    )
    .width(Length::Fill)
    .padding(Padding::from([8, 14]));

    let divider = container(Row::new())
        .width(Length::Fill)
        .height(Length::Fixed(1.0))
        .style(style::hairline_rule(theme));

    let mut rows = Column::new().spacing(2).width(Length::Fill);
    for (idx, entry) in laps.iter().enumerate().rev() {
        let is_fastest = fastest_idx == Some(idx);
        let is_slowest = slowest_idx == Some(idx);

        let split_color = if is_fastest {
            theme.fastest_lap_color()
        } else if is_slowest {
            theme.slowest_lap_color()
        } else {
            theme.fg
        };

        let mut lap_col = Row::new()
            .spacing(8)
            .align_y(Alignment::Center)
            .width(Length::FillPortion(3))
            .push(
                text(format!("#{:02}", entry.number))
                    .size(13)
                    .font(style::mono_bold_font())
                    .color(theme.fg_muted),
            );

        if is_fastest {
            let c = theme.fastest_lap_color();
            lap_col = lap_col.push(style::badge_pill(
                "Fastest",
                mix(theme.card_bg, c, 0.20),
                c,
            ));
        } else if is_slowest {
            let c = theme.slowest_lap_color();
            lap_col = lap_col.push(style::badge_pill(
                "Slowest",
                mix(theme.card_bg, c, 0.20),
                c,
            ));
        }

        let row_bg = if is_fastest {
            Some(iced_core::Background::Color(mix(
                theme.card_bg,
                theme.profiles[0],
                0.08,
            )))
        } else if is_slowest {
            Some(iced_core::Background::Color(mix(
                theme.card_bg,
                theme.danger,
                0.08,
            )))
        } else {
            None
        };

        let row_item = container(
            Row::new()
                .spacing(10)
                .align_y(Alignment::Center)
                .push(lap_col)
                .push(
                    text(format_lap_duration(entry.lap_duration))
                        .size(13)
                        .font(style::mono_bold_font())
                        .color(split_color)
                        .width(Length::FillPortion(3))
                        .align_x(Horizontal::Right),
                )
                .push(
                    text(format_lap_duration(entry.total_duration))
                        .size(13)
                        .font(style::mono_font())
                        .color(theme.fg_muted)
                        .width(Length::FillPortion(3))
                        .align_x(Horizontal::Right),
                ),
        )
        .width(Length::Fill)
        .padding(Padding::from([7, 14]))
        .style(move |_| iced_widget::container::Style {
            background: row_bg,
            border: iced_core::Border {
                radius: 6.0.into(),
                ..Default::default()
            },
            ..Default::default()
        });

        rows = rows.push(row_item);
    }

    container(
        Column::new()
            .width(Length::Fill)
            .height(Length::Fill)
            .push(header_row)
            .push(divider)
            .push(
                scrollable(
                    container(rows)
                        .width(Length::Fill)
                        .padding(Padding::from([4, 4])),
                )
                .width(Length::Fill)
                .height(Length::Fill)
                .style(style::clean_scrollable(theme)),
            ),
    )
    .width(Length::Fill)
    .height(Length::Fill)
    .style(style::flat_card(theme, 12.0))
    .into()
}
