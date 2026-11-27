//! World Clocks tab: local time hero card, offline IANA timezone search,
//! reorderable world clock cards, and warm first-launch empty state.

use crate::icons::render_icon;
use crate::model::format_clock_parts;
use crate::model::world::{QUICK_ADD_ZONES, WorldClockSnapshot, snapshot_zone_against};
use crate::theme::{contrasting_fg, mix};
use crate::ui::app::ClockApp;
use crate::ui::{COMPACT_WIDTH, Element, Message, style};
use chrono::Timelike;
use iced_core::alignment::{Horizontal, Vertical};
use iced_core::{Alignment, Length, Padding};
use iced_widget::{Column, Row, button, container, scrollable, text, text_input, tooltip};

pub fn view(app: &ClockApp) -> Element<'_, Message> {
    let theme = app.theme;
    let compact = app.window_size.width < COMPACT_WIDTH;

    let mut content = Column::new()
        .spacing(12)
        .width(Length::Fill)
        .push(local_hero_card(app, compact));

    if app.world_search_open {
        content = content.push(search_panel(app));
    }

    let snapshots = app.world.snapshot_all(app.now_local, app.use_24h);
    if snapshots.is_empty() && !app.world_search_open {
        content = content.push(empty_state(app));
    } else if !snapshots.is_empty() {
        let count = snapshots.len();
        let mut cards = Column::new().spacing(8).width(Length::Fill);
        for (idx, snap) in snapshots.into_iter().enumerate() {
            cards = cards.push(zone_card(app, snap, idx, count, compact));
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

fn local_hero_card(app: &ClockApp, compact: bool) -> Element<'_, Message> {
    let theme = app.theme;
    let now = app.now_local;
    let (time_hm, meridiem) =
        format_clock_parts(now.hour() as u8, now.minute() as u8, None, app.use_24h);
    let secs = format!(":{:02}", now.second().min(59));
    let date_label = now.format("%A, %B %-d, %Y").to_string();
    let tz_meta = format!("Local · {} (UTC{})", now.format("%Z"), now.format("%:z"));

    let mut time_row = Row::new()
        .spacing(2)
        .align_y(Alignment::End)
        .push(
            text(time_hm)
                .size(if compact { 32 } else { 40 })
                .font(style::mono_bold_font())
                .color(theme.fg),
        )
        .push(
            text(secs)
                .size(if compact { 18 } else { 22 })
                .font(style::mono_font())
                .color(theme.fg_muted),
        );

    if let Some(m) = meridiem {
        time_row = time_row.push(
            container(
                text(m)
                    .size(if compact { 13 } else { 15 })
                    .font(style::bold_font())
                    .color(theme.accent),
            )
            .padding(Padding {
                top: 0.0,
                right: 0.0,
                bottom: 4.0,
                left: 6.0,
            }),
        );
    }

    let left_col = Column::new()
        .spacing(4)
        .push(
            text(tz_meta)
                .size(12)
                .font(style::bold_font())
                .color(theme.accent),
        )
        .push(time_row)
        .push(text(date_label).size(13).color(theme.fg_muted));

    let add_label = if app.world_search_open {
        "Close"
    } else {
        "Add City"
    };
    let add_icon = if app.world_search_open { "close" } else { "plus" };
    let add_fg = if app.world_search_open {
        theme.fg
    } else {
        contrasting_fg(theme.accent)
    };

    let search_open = app.world_search_open;
    let add_btn = button(
        Row::new()
            .spacing(6)
            .align_y(Alignment::Center)
            .push(render_icon(add_icon, 14.0, add_fg))
            .push(text(add_label).size(13).font(style::bold_font())),
    )
    .padding(Padding::from([8, 12]))
    .style(move |t, status| {
        if search_open {
            style::secondary_button(theme)(t, status)
        } else {
            style::primary_button(theme)(t, status)
        }
    })
    .on_press(Message::ToggleWorldSearch);

    let add_btn = style::tooltip(
        theme,
        add_btn,
        if app.world_search_open {
            "Close timezone search (Esc)"
        } else {
            "Search offline IANA timezones"
        },
        tooltip::Position::Bottom,
    );

    container(
        Row::new()
            .spacing(12)
            .align_y(Alignment::Center)
            .push(left_col)
            .push(style::h_spacer(Length::Fill))
            .push(add_btn),
    )
    .width(Length::Fill)
    .padding(Padding::from([14, 16]))
    .style(style::accent_card(theme, 12.0))
    .into()
}

fn search_panel(app: &ClockApp) -> Element<'_, Message> {
    let theme = app.theme;

    let mut search_bar = Row::new()
        .spacing(8)
        .align_y(Alignment::Center)
        .push(render_icon("search", 15.0, theme.fg_muted))
        .push(
            text_input(
                "Search city, region, or IANA zone (e.g. Tokyo, London, UTC)...",
                &app.world_search_query,
            )
            .on_input(Message::WorldSearchChanged)
            .padding(Padding::from([7, 10]))
            .size(13)
            .width(Length::Fill)
            .style(style::text_input_style(theme)),
        );

    if !app.world_search_query.is_empty() {
        search_bar = search_bar.push(style::tooltip(
            theme,
            button(render_icon("close", 13.0, theme.fg_muted))
                .padding(Padding::from([6, 6]))
                .style(style::icon_button(theme, false))
                .on_press(Message::ClearWorldSearch),
            "Clear search",
            tooltip::Position::Bottom,
        ));
    }

    let matches = app.world.search(&app.world_search_query, 32);
    let mut results_col = Column::new().spacing(4).width(Length::Fill);

    if matches.is_empty() {
        results_col = results_col.push(
            container(
                text("No matching IANA timezones found.")
                    .size(13)
                    .color(theme.fg_muted),
            )
            .width(Length::Fill)
            .padding(Padding::from([14, 8]))
            .align_x(Horizontal::Center),
        );
    } else {
        for entry in matches {
            let already_added = app.world.has_zone(entry.tz);
            let preview = snapshot_zone_against(entry.tz, None, app.now_local, app.use_24h);
            let time_text = match preview.meridiem {
                Some(m) => format!("{} {m}", preview.time_hm),
                None => preview.time_hm,
            };

            let info = Column::new()
                .spacing(1)
                .push(
                    text(entry.city.clone())
                        .size(13)
                        .font(style::bold_font())
                        .color(theme.fg),
                )
                .push(
                    text(format!("{} · {}", entry.iana, preview.offset_relation))
                        .size(11)
                        .color(theme.fg_muted),
                );

            let right = Row::new()
                .spacing(8)
                .align_y(Alignment::Center)
                .push(
                    text(time_text)
                        .size(13)
                        .font(style::mono_font())
                        .color(theme.fg_muted),
                )
                .push(if already_added {
                    style::badge_pill(
                        "Added",
                        mix(theme.card_bg, theme.profiles[0], 0.22),
                        theme.profiles[0],
                    )
                } else {
                    render_icon("plus", 14.0, theme.accent)
                });

            let row_btn = button(
                Row::new()
                    .spacing(10)
                    .align_y(Alignment::Center)
                    .push(info)
                    .push(style::h_spacer(Length::Fill))
                    .push(right),
            )
            .width(Length::Fill)
            .padding(Padding::from([7, 10]))
            .style(style::subtle_row_button(theme, already_added))
            .on_press_maybe((!already_added).then(|| Message::AddWorldZone(entry.iana.to_string())));

            results_col = results_col.push(row_btn);
        }
    }

    let hint = if app.world_search_query.trim().is_empty() {
        "Popular timezones (offline IANA database)"
    } else {
        "Matching IANA timezones"
    };

    let list_view = scrollable(results_col)
        .width(Length::Fill)
        .height(Length::Fixed(210.0))
        .style(style::clean_scrollable(theme));

    container(
        Column::new()
            .spacing(8)
            .push(search_bar)
            .push(text(hint).size(11).color(theme.muted_fg()))
            .push(list_view),
    )
    .width(Length::Fill)
    .padding(Padding::from([12, 14]))
    .style(style::flat_card(theme, 12.0))
    .into()
}

fn zone_card(
    app: &ClockApp,
    snap: WorldClockSnapshot,
    index: usize,
    total: usize,
    compact: bool,
) -> Element<'_, Message> {
    let theme = app.theme;
    let cue_icon = if snap.is_daytime { "sun" } else { "moon" };
    let cue_color = if snap.is_daytime {
        theme.day_cue_color()
    } else {
        theme.night_cue_color()
    };

    let day_bg = if snap.day_relation == "Today" {
        mix(theme.card_bg, theme.fg, 0.08)
    } else {
        mix(theme.card_bg, theme.accent, 0.18)
    };
    let day_fg = if snap.day_relation == "Today" {
        theme.fg_muted
    } else {
        theme.accent
    };

    let meta_row = Row::new()
        .spacing(6)
        .align_y(Alignment::Center)
        .push(style::badge_pill(snap.day_relation, day_bg, day_fg))
        .push(
            text(snap.offset_relation)
                .size(12)
                .font(style::mono_font())
                .color(theme.fg_muted),
        )
        .push(
            text(format!("· {}", snap.tz_abbr))
                .size(11)
                .color(theme.muted_fg()),
        );

    let left = Column::new()
        .spacing(4)
        .push(
            Row::new()
                .spacing(7)
                .align_y(Alignment::Center)
                .push(render_icon(cue_icon, 14.0, cue_color))
                .push(
                    text(snap.city)
                        .size(15)
                        .font(style::bold_font())
                        .color(theme.fg),
                )
                .push(text(snap.region).size(12).color(theme.muted_fg())),
        )
        .push(meta_row);

    let mut time_row = Row::new()
        .spacing(2)
        .align_y(Alignment::End)
        .push(
            text(snap.time_hm)
                .size(if compact { 20 } else { 24 })
                .font(style::mono_bold_font())
                .color(theme.fg),
        )
        .push(
            text(format!(":{}", snap.seconds))
                .size(13)
                .font(style::mono_font())
                .color(theme.muted_fg()),
        );

    if let Some(m) = snap.meridiem {
        time_row = time_row.push(
            container(
                text(m)
                    .size(11)
                    .font(style::bold_font())
                    .color(theme.accent),
            )
            .padding(Padding {
                top: 0.0,
                right: 0.0,
                bottom: 2.0,
                left: 4.0,
            }),
        );
    }

    let up_btn = style::tooltip(
        theme,
        button(render_icon(
            "chevron_up",
            13.0,
            if index > 0 {
                theme.fg_muted
            } else {
                theme.muted_fg()
            },
        ))
        .padding(Padding::from([4, 5]))
        .style(style::icon_button(theme, false))
        .on_press_maybe((index > 0).then_some(Message::MoveWorldZoneUp(index))),
        "Move up",
        tooltip::Position::Top,
    );

    let down_btn = style::tooltip(
        theme,
        button(render_icon(
            "chevron_down",
            13.0,
            if index + 1 < total {
                theme.fg_muted
            } else {
                theme.muted_fg()
            },
        ))
        .padding(Padding::from([4, 5]))
        .style(style::icon_button(theme, false))
        .on_press_maybe((index + 1 < total).then_some(Message::MoveWorldZoneDown(index))),
        "Move down",
        tooltip::Position::Top,
    );

    let del_btn = style::tooltip(
        theme,
        button(render_icon("trash", 14.0, theme.fg_muted))
            .padding(Padding::from([5, 6]))
            .style(style::close_button(theme))
            .on_press(Message::RemoveWorldZone(snap.tz)),
        "Remove world clock",
        tooltip::Position::Top,
    );

    let actions = Row::new()
        .spacing(2)
        .align_y(Alignment::Center)
        .push(up_btn)
        .push(down_btn)
        .push(del_btn);

    let right = Row::new()
        .spacing(if compact { 8 } else { 14 })
        .align_y(Alignment::Center)
        .push(time_row)
        .push(actions);

    container(
        Row::new()
            .spacing(10)
            .align_y(Alignment::Center)
            .push(left)
            .push(style::h_spacer(Length::Fill))
            .push(right),
    )
    .width(Length::Fill)
    .padding(Padding::from([12, 14]))
    .style(style::flat_card(theme, 11.0))
    .into()
}

fn empty_state(app: &ClockApp) -> Element<'_, Message> {
    let theme = app.theme;

    let mut quick_row = Row::new().spacing(8).align_y(Alignment::Center);
    for &(iana, label) in QUICK_ADD_ZONES {
        quick_row = quick_row.push(
            button(
                Row::new()
                    .spacing(5)
                    .align_y(Alignment::Center)
                    .push(render_icon("plus", 12.0, theme.accent))
                    .push(text(label).size(12).font(style::bold_font()).color(theme.fg)),
            )
            .padding(Padding::from([6, 10]))
            .style(style::secondary_button(theme))
            .on_press(Message::AddWorldZone(iana.to_string())),
        );
    }

    container(
        Column::new()
            .spacing(10)
            .align_x(Alignment::Center)
            .push(render_icon("globe", 34.0, theme.accent))
            .push(
                text("Track time around the world")
                    .size(16)
                    .font(style::bold_font())
                    .color(theme.fg),
            )
            .push(
                text("Compare cities and UTC offsets offline using the full IANA timezone database.")
                    .size(13)
                    .color(theme.fg_muted),
            )
            .push(style::v_spacer(Length::Fixed(4.0)))
            .push(quick_row),
    )
    .width(Length::Fill)
    .padding(Padding::from([28, 20]))
    .align_x(Horizontal::Center)
    .align_y(Vertical::Center)
    .style(style::flat_card(theme, 12.0))
    .into()
}
