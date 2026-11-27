//! Centralized Iced 0.14.2 styling helpers driven exclusively by `AppTheme` (Matugen `dusky.json`).

use crate::icons::render_icon;
use crate::theme::{AppTheme, contrasting_fg, mix};
use crate::ui::{Element, ToastKind};
use iced_core::alignment::{Horizontal, Vertical};
use iced_core::{Background, Border, Color, Font, Length, Padding, Shadow, Vector};
use iced_widget::{Column, Row, button, container, scrollable, text, text_input};
use std::time::Duration;

const TOOLTIP_DELAY: Duration = Duration::from_millis(450);

pub const MAX_CONTENT_WIDTH: f32 = 820.0;
pub const PROGRESS_BAR_HEIGHT: f32 = 6.0;

pub fn regular_font() -> Font {
    Font::with_name(crate::fonts::DEFAULT_FAMILY)
}

pub fn bold_font() -> Font {
    Font {
        weight: iced_core::font::Weight::Bold,
        ..Font::with_name(crate::fonts::DEFAULT_FAMILY)
    }
}

pub fn mono_font() -> Font {
    Font::MONOSPACE
}

pub fn mono_bold_font() -> Font {
    Font {
        weight: iced_core::font::Weight::Bold,
        ..Font::MONOSPACE
    }
}

/// Zero-allocation horizontal spacer immune to Iced Space API changes.
pub fn h_spacer<'a, Message: 'a>(width: impl Into<Length>) -> Element<'a, Message> {
    Row::new().width(width).into()
}

/// Zero-allocation vertical spacer immune to Iced Space API changes.
pub fn v_spacer<'a, Message: 'a>(height: impl Into<Length>) -> Element<'a, Message> {
    Column::new().height(height).into()
}

/// Centers scrollable tab content within a clean `MAX_CONTENT_WIDTH` column so
/// wide/tiled Hyprland windows keep balanced proportions while pinning scrollbars
/// to the outer window edge.
pub fn centered_page<'a, Message: 'a>(
    content: impl Into<Element<'a, Message>>,
    padding: Padding,
) -> Element<'a, Message> {
    container(
        container(content)
            .width(Length::Fill)
            .max_width(MAX_CONTENT_WIDTH),
    )
    .width(Length::Fill)
    .padding(padding)
    .align_x(Horizontal::Center)
    .into()
}

/// Full-height variant of `centered_page` for layouts that manage their own
/// internal scrollable region (such as the Stopwatch lap list).
pub fn centered_page_fill<'a, Message: 'a>(
    content: impl Into<Element<'a, Message>>,
    padding: Padding,
) -> Element<'a, Message> {
    container(
        container(content)
            .width(Length::Fill)
            .height(Length::Fill)
            .max_width(MAX_CONTENT_WIDTH),
    )
    .width(Length::Fill)
    .height(Length::Fill)
    .padding(padding)
    .align_x(Horizontal::Center)
    .into()
}

/// Soft 52 px circular tinted icon medallion for empty states and alert modals.
pub fn icon_medallion<'a, Message: 'static>(
    theme: AppTheme,
    icon_name: &str,
    tint: Color,
) -> Element<'a, Message> {
    let fill = mix(
        theme.card_bg,
        tint,
        if theme.is_light() { 0.16 } else { 0.14 },
    );
    let ring = mix(
        theme.card_bg,
        tint,
        if theme.is_light() { 0.36 } else { 0.34 },
    );

    container(render_icon(icon_name, 24.0, tint))
        .width(Length::Fixed(52.0))
        .height(Length::Fixed(52.0))
        .align_x(Horizontal::Center)
        .align_y(Vertical::Center)
        .style(move |_| container::Style {
            background: Some(Background::Color(fill)),
            border: Border {
                color: ring,
                width: 1.0,
                radius: 999.0.into(),
            },
            ..Default::default()
        })
        .into()
}

/// Crisp, zero-allocation quad-based horizontal progress bar (`0..=1000` permille).
pub fn progress_bar<'a, Message: 'a>(
    theme: AppTheme,
    permille: u16,
    completed: bool,
    height: f32,
) -> Element<'a, Message> {
    let clamped = permille.min(1000);
    let radius = height * 0.5;
    let fill_color = theme.progress_fill(completed);
    let track_color = theme.progress_track();

    let mut row = Row::new()
        .width(Length::Fill)
        .height(Length::Fixed(height))
        .spacing(0);

    if clamped > 0 {
        row = row.push(
            container(Row::new())
                .width(Length::FillPortion(clamped))
                .height(Length::Fill)
                .style(move |_| container::Style {
                    background: Some(Background::Color(fill_color)),
                    border: Border {
                        radius: radius.into(),
                        ..Default::default()
                    },
                    ..Default::default()
                }),
        );
    }

    if clamped < 1000 {
        row = row.push(
            Row::new()
                .width(Length::FillPortion(1000 - clamped))
                .height(Length::Fill),
        );
    }

    container(row)
        .width(Length::Fill)
        .height(Length::Fixed(height))
        .style(move |_| container::Style {
            background: Some(Background::Color(track_color)),
            border: Border {
                radius: radius.into(),
                ..Default::default()
            },
            ..Default::default()
        })
        .into()
}

pub fn dot_indicator<'a, Message: 'a>(color: Color, size: f32) -> Element<'a, Message> {
    container(Row::new())
        .width(Length::Fixed(size))
        .height(Length::Fixed(size))
        .style(move |_| container::Style {
            background: Some(Background::Color(color)),
            border: Border {
                radius: (size * 0.5).into(),
                ..Default::default()
            },
            ..Default::default()
        })
        .into()
}

pub fn badge_pill<'a, Message: 'a>(
    label: impl Into<String>,
    bg: Color,
    fg: Color,
) -> Element<'a, Message> {
    container(
        text(label.into())
            .size(11)
            .font(bold_font())
            .color(fg),
    )
    .padding(Padding::from([2, 7]))
    .style(move |_| container::Style {
        background: Some(Background::Color(bg)),
        text_color: Some(fg),
        border: Border {
            radius: 999.0.into(),
            ..Default::default()
        },
        ..Default::default()
    })
    .into()
}

pub fn root_shell(theme: AppTheme) -> impl Fn(&iced_core::Theme) -> container::Style {
    move |_| container::Style {
        background: Some(Background::Color(theme.bg)),
        text_color: Some(theme.fg),
        ..Default::default()
    }
}

pub fn header_bar(theme: AppTheme) -> impl Fn(&iced_core::Theme) -> container::Style {
    move |_| container::Style {
        background: Some(Background::Color(theme.chrome_bg())),
        text_color: Some(theme.fg),
        ..Default::default()
    }
}

pub fn hairline_rule(theme: AppTheme) -> impl Fn(&iced_core::Theme) -> container::Style {
    move |_| container::Style {
        background: Some(Background::Color(theme.grid_line())),
        ..Default::default()
    }
}

pub fn tooltip_surface(theme: AppTheme) -> impl Fn(&iced_core::Theme) -> container::Style {
    move |_| container::Style {
        background: Some(Background::Color(theme.card_bg)),
        text_color: Some(theme.fg),
        border: Border {
            color: theme.surface_border(),
            width: 1.0,
            radius: 8.0.into(),
        },
        shadow: Shadow {
            color: Color::from_rgba(0.0, 0.0, 0.0, if theme.is_light() { 0.14 } else { 0.44 }),
            offset: Vector::new(0.0, 4.0),
            blur_radius: 12.0,
        },
        ..Default::default()
    }
}

pub fn rich_tooltip<'a, Message: 'a>(
    theme: AppTheme,
    content: impl Into<Element<'a, Message>>,
    tip: impl Into<Element<'a, Message>>,
    position: iced_widget::tooltip::Position,
) -> Element<'a, Message> {
    let tip_box = container(tip)
        .padding(Padding::from([5, 9]))
        .max_width(280.0);

    iced_widget::tooltip(content, tip_box, position)
        .gap(6.0)
        .padding(0.0)
        .delay(TOOLTIP_DELAY)
        .snap_within_viewport(true)
        .style(tooltip_surface(theme))
        .into()
}

pub fn tooltip<'a, Message: 'a>(
    theme: AppTheme,
    content: impl Into<Element<'a, Message>>,
    label: impl Into<String>,
    position: iced_widget::tooltip::Position,
) -> Element<'a, Message> {
    rich_tooltip(
        theme,
        content,
        text(label.into()).size(12).color(theme.fg),
        position,
    )
}

pub fn card_surface(theme: AppTheme, radius: f32) -> impl Fn(&iced_core::Theme) -> container::Style {
    move |_| container::Style {
        background: Some(Background::Color(theme.card_bg)),
        text_color: Some(theme.fg),
        border: Border {
            color: theme.surface_border(),
            width: 1.0,
            radius: radius.into(),
        },
        shadow: Shadow {
            color: Color::from_rgba(0.0, 0.0, 0.0, if theme.is_light() { 0.14 } else { 0.42 }),
            offset: Vector::new(0.0, 8.0),
            blur_radius: 22.0,
        },
        ..Default::default()
    }
}

pub fn flat_card(theme: AppTheme, radius: f32) -> impl Fn(&iced_core::Theme) -> container::Style {
    move |_| container::Style {
        background: Some(Background::Color(theme.card_bg)),
        text_color: Some(theme.fg),
        border: Border {
            color: theme.grid_line(),
            width: 1.0,
            radius: radius.into(),
        },
        ..Default::default()
    }
}

/// Slightly crisper border separation for enabled/active cards without full accent fill.
pub fn active_card(theme: AppTheme, radius: f32) -> impl Fn(&iced_core::Theme) -> container::Style {
    move |_| container::Style {
        background: Some(Background::Color(theme.card_bg)),
        text_color: Some(theme.fg),
        border: Border {
            color: theme.surface_border(),
            width: 1.0,
            radius: radius.into(),
        },
        ..Default::default()
    }
}

pub fn accent_card(theme: AppTheme, radius: f32) -> impl Fn(&iced_core::Theme) -> container::Style {
    move |_| container::Style {
        background: Some(Background::Color(mix(
            theme.card_bg,
            theme.accent,
            if theme.is_light() { 0.09 } else { 0.07 },
        ))),
        text_color: Some(theme.fg),
        border: Border {
            color: mix(theme.card_bg, theme.accent, 0.40),
            width: 1.0,
            radius: radius.into(),
        },
        ..Default::default()
    }
}

pub fn completed_card(
    theme: AppTheme,
    radius: f32,
) -> impl Fn(&iced_core::Theme) -> container::Style {
    move |_| container::Style {
        background: Some(Background::Color(mix(
            theme.card_bg,
            theme.profiles[0],
            if theme.is_light() { 0.14 } else { 0.11 },
        ))),
        text_color: Some(theme.fg),
        border: Border {
            color: mix(theme.card_bg, theme.profiles[0], 0.58),
            width: 1.2,
            radius: radius.into(),
        },
        ..Default::default()
    }
}

pub fn ringing_card(theme: AppTheme, radius: f32) -> impl Fn(&iced_core::Theme) -> container::Style {
    move |_| container::Style {
        background: Some(Background::Color(theme.ringing_bg())),
        text_color: Some(theme.fg),
        border: Border {
            color: theme.ringing_border(),
            width: 1.5,
            radius: radius.into(),
        },
        shadow: Shadow {
            color: Color::from_rgba(0.0, 0.0, 0.0, if theme.is_light() { 0.16 } else { 0.48 }),
            offset: Vector::new(0.0, 10.0),
            blur_radius: 26.0,
        },
        ..Default::default()
    }
}

/// Recessed segmented-control well over `chrome_bg()` for clear visual hierarchy.
pub fn segmented_track(theme: AppTheme) -> impl Fn(&iced_core::Theme) -> container::Style {
    move |_| container::Style {
        background: Some(Background::Color(theme.input_bg())),
        border: Border {
            color: theme.grid_line(),
            width: 1.0,
            radius: 9.0.into(),
        },
        ..Default::default()
    }
}

pub fn backdrop_scrim(theme: AppTheme) -> impl Fn(&iced_core::Theme) -> container::Style {
    move |_| container::Style {
        background: Some(Background::Color(theme.backdrop())),
        ..Default::default()
    }
}

pub fn error_banner(theme: AppTheme) -> impl Fn(&iced_core::Theme) -> container::Style {
    move |_| container::Style {
        background: Some(Background::Color(mix(theme.card_bg, theme.danger_bg, 0.45))),
        text_color: Some(theme.danger_fg),
        border: Border {
            color: theme.danger,
            width: 1.0,
            radius: 8.0.into(),
        },
        ..Default::default()
    }
}

pub fn warning_banner(theme: AppTheme) -> impl Fn(&iced_core::Theme) -> container::Style {
    move |_| container::Style {
        background: Some(Background::Color(mix(
            theme.card_bg,
            theme.tertiary,
            if theme.is_light() { 0.18 } else { 0.15 },
        ))),
        text_color: Some(theme.fg),
        border: Border {
            color: mix(theme.card_bg, theme.tertiary, 0.56),
            width: 1.0,
            radius: 8.0.into(),
        },
        ..Default::default()
    }
}

pub fn toast_card(
    theme: AppTheme,
    kind: ToastKind,
) -> impl Fn(&iced_core::Theme) -> container::Style {
    let accent = match kind {
        ToastKind::Info => theme.accent,
        ToastKind::Success => theme.profiles[0],
        ToastKind::Warning => theme.tertiary,
        ToastKind::Error => theme.danger,
    };
    move |_| container::Style {
        background: Some(Background::Color(mix(theme.card_bg, accent, 0.16))),
        text_color: Some(theme.fg),
        border: Border {
            color: mix(theme.card_bg, accent, 0.58),
            width: 1.0,
            radius: 10.0.into(),
        },
        shadow: Shadow {
            color: Color::from_rgba(0.0, 0.0, 0.0, 0.35),
            offset: Vector::new(0.0, 6.0),
            blur_radius: 16.0,
        },
        ..Default::default()
    }
}

pub fn completion_banner(theme: AppTheme) -> impl Fn(&iced_core::Theme) -> container::Style {
    move |_| container::Style {
        background: Some(Background::Color(mix(
            theme.card_bg,
            theme.profiles[0],
            if theme.is_light() { 0.18 } else { 0.15 },
        ))),
        text_color: Some(theme.fg),
        border: Border {
            color: mix(theme.card_bg, theme.profiles[0], 0.55),
            width: 1.0,
            radius: 10.0.into(),
        },
        ..Default::default()
    }
}

pub fn segment_button(
    theme: AppTheme,
    selected: bool,
) -> impl Fn(&iced_core::Theme, button::Status) -> button::Style {
    move |_, status| {
        if selected {
            let fill = match status {
                button::Status::Hovered => theme.accent_hover,
                button::Status::Pressed => mix(theme.accent, theme.bg, 0.16),
                _ => theme.accent,
            };
            button::Style {
                background: Some(Background::Color(fill)),
                text_color: contrasting_fg(fill),
                border: Border {
                    color: fill,
                    width: 1.0,
                    radius: 6.5.into(),
                },
                ..Default::default()
            }
        } else {
            let (bg, fg, border_col) = match status {
                button::Status::Hovered => (
                    Some(Background::Color(theme.control_hover())),
                    theme.fg,
                    mix(theme.input_bg(), theme.hover_border(), 0.55),
                ),
                button::Status::Pressed => (
                    Some(Background::Color(mix(
                        theme.control_hover(),
                        theme.accent,
                        0.16,
                    ))),
                    theme.fg,
                    theme.hover_border(),
                ),
                _ => (
                    None,
                    mix(theme.fg, theme.fg_muted, 0.35),
                    Color::TRANSPARENT,
                ),
            };
            button::Style {
                background: bg,
                text_color: fg,
                border: Border {
                    color: border_col,
                    width: 1.0,
                    radius: 6.5.into(),
                },
                ..Default::default()
            }
        }
    }
}

pub fn primary_button(
    theme: AppTheme,
) -> impl Fn(&iced_core::Theme, button::Status) -> button::Style {
    move |_, status| {
        let (bg, fg, border_col) = match status {
            button::Status::Active => (theme.accent, contrasting_fg(theme.accent), theme.accent),
            button::Status::Hovered => (
                theme.accent_hover,
                contrasting_fg(theme.accent_hover),
                theme.accent_hover,
            ),
            button::Status::Pressed => {
                let pressed = mix(theme.accent, theme.bg, 0.18);
                (pressed, contrasting_fg(pressed), pressed)
            }
            button::Status::Disabled => (
                mix(theme.card_bg, theme.accent, 0.18),
                theme.muted_fg(),
                theme.grid_line_subtle(),
            ),
        };
        button::Style {
            background: Some(Background::Color(bg)),
            text_color: fg,
            border: Border {
                color: border_col,
                width: 1.0,
                radius: 8.0.into(),
            },
            ..Default::default()
        }
    }
}

pub fn secondary_button(
    theme: AppTheme,
) -> impl Fn(&iced_core::Theme, button::Status) -> button::Style {
    move |_, status| {
        let (bg, fg, border_col) = match status {
            button::Status::Active => (theme.control_bg(), theme.fg, theme.grid_line()),
            button::Status::Hovered => (theme.control_hover(), theme.fg, theme.hover_border()),
            button::Status::Pressed => (
                mix(theme.control_hover(), theme.accent, 0.16),
                theme.fg,
                theme.accent,
            ),
            button::Status::Disabled => (
                mix(theme.bg, theme.card_bg, 0.55),
                theme.muted_fg(),
                theme.grid_line_subtle(),
            ),
        };
        button::Style {
            background: Some(Background::Color(bg)),
            text_color: fg,
            border: Border {
                color: border_col,
                width: 1.0,
                radius: 8.0.into(),
            },
            ..Default::default()
        }
    }
}

pub fn danger_button(
    theme: AppTheme,
) -> impl Fn(&iced_core::Theme, button::Status) -> button::Style {
    move |_, status| {
        let (bg, fg, border_col) = match status {
            button::Status::Active => (
                mix(theme.card_bg, theme.danger_bg, 0.52),
                theme.danger_fg,
                mix(theme.card_bg, theme.danger, 0.55),
            ),
            button::Status::Hovered => (
                theme.danger_bg,
                contrasting_fg(theme.danger_bg),
                theme.danger,
            ),
            button::Status::Pressed => (
                theme.danger,
                contrasting_fg(theme.danger),
                theme.danger,
            ),
            button::Status::Disabled => (
                theme.card_bg,
                theme.muted_fg(),
                theme.grid_line_subtle(),
            ),
        };
        button::Style {
            background: Some(Background::Color(bg)),
            text_color: fg,
            border: Border {
                color: border_col,
                width: 1.0,
                radius: 8.0.into(),
            },
            ..Default::default()
        }
    }
}

pub fn icon_button(
    theme: AppTheme,
    active: bool,
) -> impl Fn(&iced_core::Theme, button::Status) -> button::Style {
    move |_, status| {
        let (background, text_color, border_col) = match (active, status) {
            (true, button::Status::Active) => (
                Some(Background::Color(mix(
                    theme.chrome_bg(),
                    theme.accent,
                    0.20,
                ))),
                theme.accent,
                mix(theme.chrome_bg(), theme.accent, 0.46),
            ),
            (true, button::Status::Hovered) => (
                Some(Background::Color(mix(
                    theme.chrome_bg(),
                    theme.accent,
                    0.30,
                ))),
                theme.accent,
                theme.accent,
            ),
            (true, button::Status::Pressed) => (
                Some(Background::Color(mix(
                    theme.chrome_bg(),
                    theme.accent,
                    0.38,
                ))),
                theme.fg,
                theme.accent,
            ),
            (false, button::Status::Active) => (
                None,
                mix(theme.fg, theme.fg_muted, 0.25),
                Color::TRANSPARENT,
            ),
            (false, button::Status::Hovered) => (
                Some(Background::Color(theme.control_hover())),
                theme.fg,
                theme.hover_border(),
            ),
            (false, button::Status::Pressed) => (
                Some(Background::Color(mix(
                    theme.control_hover(),
                    theme.accent,
                    0.18,
                ))),
                theme.fg,
                theme.accent,
            ),
            (_, button::Status::Disabled) => (None, theme.muted_fg(), Color::TRANSPARENT),
        };
        button::Style {
            background,
            text_color,
            border: Border {
                color: border_col,
                width: 1.0,
                radius: 7.0.into(),
            },
            ..Default::default()
        }
    }
}

pub fn close_button(
    theme: AppTheme,
) -> impl Fn(&iced_core::Theme, button::Status) -> button::Style {
    move |_, status| {
        let (background, text_color, border_col) = match status {
            button::Status::Active => (None, theme.fg_muted, Color::TRANSPARENT),
            button::Status::Hovered => (
                Some(Background::Color(mix(
                    theme.chrome_bg(),
                    theme.danger,
                    0.24,
                ))),
                theme.danger,
                mix(theme.chrome_bg(), theme.danger, 0.56),
            ),
            button::Status::Pressed => (
                Some(Background::Color(mix(
                    theme.chrome_bg(),
                    theme.danger,
                    0.38,
                ))),
                theme.danger,
                theme.danger,
            ),
            button::Status::Disabled => (None, theme.muted_fg(), Color::TRANSPARENT),
        };
        button::Style {
            background,
            text_color,
            border: Border {
                color: border_col,
                width: 1.0,
                radius: 7.0.into(),
            },
            ..Default::default()
        }
    }
}

pub fn toggle_chip(
    theme: AppTheme,
    selected: bool,
) -> impl Fn(&iced_core::Theme, button::Status) -> button::Style {
    move |_, status| {
        if selected {
            let fill = match status {
                button::Status::Hovered => theme.accent_hover,
                button::Status::Pressed => mix(theme.accent, theme.bg, 0.18),
                _ => theme.accent,
            };
            button::Style {
                background: Some(Background::Color(fill)),
                text_color: contrasting_fg(fill),
                border: Border {
                    color: fill,
                    width: 1.0,
                    radius: 7.0.into(),
                },
                ..Default::default()
            }
        } else {
            let (fill, fg, border_col) = match status {
                button::Status::Hovered => (theme.control_hover(), theme.fg, theme.hover_border()),
                button::Status::Pressed => (
                    mix(theme.control_hover(), theme.accent, 0.18),
                    theme.fg,
                    theme.accent,
                ),
                button::Status::Disabled => (
                    theme.input_bg(),
                    theme.muted_fg(),
                    theme.grid_line_subtle(),
                ),
                button::Status::Active => (theme.input_bg(), theme.fg, theme.surface_border()),
            };
            button::Style {
                background: Some(Background::Color(fill)),
                text_color: fg,
                border: Border {
                    color: border_col,
                    width: 1.0,
                    radius: 7.0.into(),
                },
                ..Default::default()
            }
        }
    }
}

pub fn switch_pill(
    theme: AppTheme,
    on: bool,
) -> impl Fn(&iced_core::Theme, button::Status) -> button::Style {
    move |_, status| {
        let (bg, fg, border_col) = if on {
            let fill = match status {
                button::Status::Hovered => theme.accent_hover,
                button::Status::Pressed => mix(theme.accent, theme.bg, 0.18),
                _ => theme.accent,
            };
            (fill, contrasting_fg(fill), fill)
        } else {
            match status {
                button::Status::Hovered => (theme.control_hover(), theme.fg, theme.hover_border()),
                button::Status::Pressed => (
                    mix(theme.control_hover(), theme.accent, 0.14),
                    theme.fg,
                    theme.accent,
                ),
                button::Status::Disabled => (
                    theme.input_bg(),
                    theme.muted_fg(),
                    theme.grid_line_subtle(),
                ),
                button::Status::Active => {
                    (theme.input_bg(), theme.fg_muted, theme.surface_border())
                }
            }
        };
        button::Style {
            background: Some(Background::Color(bg)),
            text_color: fg,
            border: Border {
                color: border_col,
                width: 1.0,
                radius: 999.0.into(),
            },
            ..Default::default()
        }
    }
}

pub fn subtle_row_button(
    theme: AppTheme,
    highlighted: bool,
) -> impl Fn(&iced_core::Theme, button::Status) -> button::Style {
    move |_, status| {
        let (bg, border_col) = match (highlighted, status) {
            (true, button::Status::Hovered) => (
                Some(Background::Color(mix(theme.card_bg, theme.accent, 0.22))),
                mix(theme.card_bg, theme.accent, 0.56),
            ),
            (true, _) => (
                Some(Background::Color(mix(theme.card_bg, theme.accent, 0.14))),
                mix(theme.card_bg, theme.accent, 0.42),
            ),
            (false, button::Status::Hovered) => (
                Some(Background::Color(theme.control_hover())),
                theme.hover_border(),
            ),
            (false, button::Status::Pressed) => (
                Some(Background::Color(mix(
                    theme.control_hover(),
                    theme.accent,
                    0.16,
                ))),
                theme.accent,
            ),
            (false, _) => (None, Color::TRANSPARENT),
        };
        button::Style {
            background: bg,
            text_color: theme.fg,
            border: Border {
                color: border_col,
                width: 1.0,
                radius: 8.0.into(),
            },
            ..Default::default()
        }
    }
}

/// Clickable left/center card region (used on alarm cards) that shows a crisp
/// `Pointer` cursor and subtle tonal/border lift without nesting buttons.
pub fn clickable_card_body(
    theme: AppTheme,
) -> impl Fn(&iced_core::Theme, button::Status) -> button::Style {
    move |_, status| {
        let (bg, border_col) = match status {
            button::Status::Hovered => (
                Some(Background::Color(theme.control_hover())),
                mix(theme.card_bg, theme.hover_border(), 0.72),
            ),
            button::Status::Pressed => (
                Some(Background::Color(mix(
                    theme.control_hover(),
                    theme.accent,
                    0.14,
                ))),
                theme.hover_border(),
            ),
            _ => (None, Color::TRANSPARENT),
        };
        button::Style {
            background: bg,
            text_color: theme.fg,
            border: Border {
                color: border_col,
                width: 1.0,
                radius: 8.0.into(),
            },
            ..Default::default()
        }
    }
}

pub fn text_input_style(
    theme: AppTheme,
) -> impl Fn(&iced_core::Theme, text_input::Status) -> text_input::Style {
    move |_, status| {
        let border_color = match status {
            text_input::Status::Focused { .. } => theme.accent,
            text_input::Status::Hovered => theme.hover_border(),
            text_input::Status::Active => theme.surface_border(),
            text_input::Status::Disabled => theme.grid_line_subtle(),
        };
        text_input::Style {
            background: Background::Color(theme.input_bg()),
            border: Border {
                color: border_color,
                width: if matches!(status, text_input::Status::Focused { .. }) {
                    1.5
                } else {
                    1.0
                },
                radius: 8.0.into(),
            },
            icon: theme.fg_muted,
            placeholder: theme.muted_fg(),
            value: theme.fg,
            selection: mix(theme.input_bg(), theme.accent, 0.35),
        }
    }
}

pub fn clean_scrollable(
    theme: AppTheme,
) -> impl Fn(&iced_core::Theme, scrollable::Status) -> scrollable::Style {
    move |iced_theme, status| {
        let mut style = scrollable::default(iced_theme, status);
        style.container = container::Style::default();
        style.gap = None;

        let hovered = matches!(
            status,
            scrollable::Status::Hovered {
                is_vertical_scrollbar_hovered: true,
                ..
            } | scrollable::Status::Dragged {
                is_vertical_scrollbar_dragged: true,
                ..
            }
        );

        let scroller_color = if hovered {
            mix(theme.bg, theme.accent, 0.65)
        } else {
            mix(theme.bg, theme.border, 0.55)
        };

        style.vertical_rail.background = None;
        style.vertical_rail.border = Border::default();
        style.vertical_rail.scroller.background = Background::Color(scroller_color);
        style.vertical_rail.scroller.border = Border {
            radius: 4.0.into(),
            ..Default::default()
        };

        style.horizontal_rail.background = None;
        style.horizontal_rail.border = Border::default();
        style.horizontal_rail.scroller.background = Background::Color(scroller_color);
        style.horizontal_rail.scroller.border = Border {
            radius: 4.0.into(),
            ..Default::default()
        };

        style
    }
}
