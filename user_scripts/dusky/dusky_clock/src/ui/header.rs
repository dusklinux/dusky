//! Frameless custom Wayland header bar with a full-bleed window-drag layer,
//! 4-tab switcher with live activity indicators, 12h/24h toggle, sound mute
//! toggle, and close button.

use crate::icons::render_icon;
use crate::model::ClockTab;
use crate::theme::{contrasting_fg, mix};
use crate::ui::app::ClockApp;
use crate::ui::{COMPACT_WIDTH, Element, Message, NARROW_WIDTH, style};
use iced_core::alignment::Vertical;
use iced_core::{Alignment, Length, Padding, mouse};
use iced_widget::{Column, Row, Stack, button, container, mouse_area, text, tooltip};

const HEADER_HEIGHT: f32 = 48.0;

pub fn view(app: &ClockApp) -> Element<'_, Message> {
    let theme = app.theme;
    let compact = app.window_size.width < COMPACT_WIDTH;
    let narrow = app.window_size.width < NARROW_WIDTH;

    // Left brand identity (passes pointer events through to the full-bleed drag layer).
    let mut brand_row = Row::new()
        .spacing(7)
        .align_y(Alignment::Center)
        .push(render_icon("clock", 16.0, theme.accent));

    if !compact {
        brand_row = brand_row.push(
            text("Clocks")
                .size(13)
                .font(style::bold_font())
                .color(theme.fg),
        );
    }

    let left_brand = container(brand_row)
        .padding(Padding::from([4, 4]))
        .align_y(Vertical::Center);

    // Center 4-tab segmented switcher with live indicators.
    let mut tabs_row = Row::new().spacing(2).align_y(Alignment::Center);
    for tab in ClockTab::ALL {
        let selected = app.active_tab == tab;
        let icon_fg = if selected {
            contrasting_fg(theme.accent)
        } else {
            mix(theme.fg, theme.fg_muted, 0.35)
        };

        let mut content = Row::new()
            .spacing(if narrow { 4 } else { 6 })
            .align_y(Alignment::Center)
            .push(render_icon(tab.icon_name(), 14.0, icon_fg));

        if !narrow {
            // Do not hardcode `.color(...)` here so `segment_button` controls hover/active contrast.
            content = content.push(
                text(tab.label())
                    .size(if compact { 12 } else { 13 })
                    .font(if selected {
                        style::bold_font()
                    } else {
                        style::regular_font()
                    }),
            );
        }

        if let Some(indicator) = tab_indicator(app, tab, selected) {
            content = content.push(indicator);
        }

        let tab_btn = button(content)
            .padding(if narrow {
                Padding::from([5, 10])
            } else if compact {
                Padding::from([5, 9])
            } else {
                Padding::from([5, 11])
            })
            .style(style::segment_button(theme, selected))
            .on_press(Message::SelectTab(tab));

        tabs_row = tabs_row.push(style::tooltip(
            theme,
            tab_btn,
            format!("{} ({})", tab.label(), tab.shortcut_hint()),
            tooltip::Position::Bottom,
        ));
    }

    let tab_switcher = container(tabs_row)
        .padding(Padding::from([3, 3]))
        .style(style::segmented_track(theme));

    // Right controls: 12h/24h toggle, global sound mute toggle, close button.
    let format_label = if app.use_24h { "24h" } else { "12h" };
    let format_btn = style::tooltip(
        theme,
        button(text(format_label).size(12).font(style::mono_bold_font()))
            .padding(Padding::from([5, 8]))
            .style(style::icon_button(theme, !app.use_24h))
            .on_press(Message::Toggle24h),
        if app.use_24h {
            "Switch to 12-hour format"
        } else {
            "Switch to 24-hour format"
        },
        tooltip::Position::Bottom,
    );

    let sound_icon = if app.sound_enabled {
        "volume_on"
    } else {
        "volume_off"
    };
    let sound_color = if app.sound_enabled {
        theme.fg_muted
    } else {
        theme.danger
    };
    let sound_btn = style::tooltip(
        theme,
        button(render_icon(sound_icon, 15.0, sound_color))
            .padding(Padding::from([6, 7]))
            .style(style::icon_button(theme, !app.sound_enabled))
            .on_press(Message::ToggleGlobalSound),
        if app.sound_enabled {
            "Mute alarm & timer sounds"
        } else {
            "Unmute alarm & timer sounds"
        },
        tooltip::Position::Bottom,
    );

    let close_btn = style::tooltip(
        theme,
        button(render_icon("close", 15.0, theme.fg_muted))
            .padding(Padding::from([6, 7]))
            .style(style::close_button(theme))
            .on_press(Message::CloseRequested),
        "Close (Ctrl+Q)",
        tooltip::Position::Bottom,
    );

    let right_controls = Row::new()
        .spacing(4)
        .align_y(Alignment::Center)
        .push(format_btn)
        .push(sound_btn)
        .push(close_btn);

    // Bottom full-bleed drag layer covers all padding and gaps with `Grab` cursor,
    // while top-layer interactive buttons naturally capture clicks and show `Pointer`.
    let drag_backdrop = mouse_area(
        container(Row::new())
            .width(Length::Fill)
            .height(Length::Fill),
    )
    .on_press(Message::DragWindow)
    .interaction(mouse::Interaction::Grab);

    let controls_layer = container(
        Row::new()
            .spacing(8)
            .align_y(Alignment::Center)
            .push(left_brand)
            .push(style::h_spacer(Length::Fill))
            .push(tab_switcher)
            .push(style::h_spacer(Length::Fill))
            .push(right_controls),
    )
    .width(Length::Fill)
    .height(Length::Fill)
    .padding(Padding::from([0, 12]))
    .align_y(Vertical::Center);

    let bar = container(
        Stack::new()
            .width(Length::Fill)
            .height(Length::Fixed(HEADER_HEIGHT))
            .push(drag_backdrop)
            .push(controls_layer),
    )
    .width(Length::Fill)
    .style(style::header_bar(theme));

    let rule = container(Row::new())
        .width(Length::Fill)
        .height(Length::Fixed(1.0))
        .style(style::hairline_rule(theme));

    Column::new().push(bar).push(rule).into()
}

fn tab_indicator<'a>(
    app: &ClockApp,
    tab: ClockTab,
    selected: bool,
) -> Option<Element<'a, Message>> {
    let theme = app.theme;
    match tab {
        ClockTab::World => None,
        ClockTab::Alarms => {
            if app.alarms.any_ringing() {
                Some(style::dot_indicator(theme.tertiary, 7.0))
            } else {
                let count = app.alarms.active_count();
                if count > 0 {
                    let (bg, fg) = if selected {
                        (
                            mix(theme.accent, contrasting_fg(theme.accent), 0.20),
                            contrasting_fg(theme.accent),
                        )
                    } else {
                        (mix(theme.card_bg, theme.accent, 0.22), theme.accent)
                    };
                    Some(style::badge_pill(count.to_string(), bg, fg))
                } else {
                    None
                }
            }
        }
        ClockTab::Stopwatch => {
            if app.stopwatch.is_running() {
                let color = if selected {
                    contrasting_fg(theme.accent)
                } else {
                    theme.profiles[0]
                };
                Some(style::dot_indicator(color, 6.5))
            } else if app.stopwatch.is_paused() {
                let color = if selected {
                    contrasting_fg(theme.accent)
                } else {
                    theme.tertiary
                };
                Some(style::dot_indicator(color, 6.5))
            } else {
                None
            }
        }
        ClockTab::Timers => {
            if !app.timers.completed_notices.is_empty() {
                Some(style::dot_indicator(theme.profiles[0], 7.0))
            } else {
                let running = app.timers.running_count();
                if running > 0 {
                    let (bg, fg) = if selected {
                        (
                            mix(theme.accent, contrasting_fg(theme.accent), 0.20),
                            contrasting_fg(theme.accent),
                        )
                    } else {
                        (mix(theme.card_bg, theme.accent, 0.22), theme.accent)
                    };
                    Some(style::badge_pill(running.to_string(), bg, fg))
                } else {
                    None
                }
            }
        }
    }
}
