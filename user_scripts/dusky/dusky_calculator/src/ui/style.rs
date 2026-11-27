//! Centralized Iced 0.14 styling helpers driven exclusively by `AppTheme` (Matugen `dusky.json`).

use crate::theme::{AppTheme, contrasting_fg, mix};
use crate::ui::{Element, ToastKind};
use iced_core::{Background, Border, Color, Font, Padding, Shadow, Vector};
use iced_widget::{button, container, scrollable, text, text_input};
use std::time::Duration;

const TOOLTIP_DELAY: Duration = Duration::from_millis(450);

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum InlineTone {
    Primary,
    Muted,
    Accent,
    DangerMuted,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum KeyKind {
    Digit,
    Operator,
    Function,
    Accent,
    Clear,
    ToggleActive,
}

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

pub fn display_card(theme: AppTheme) -> impl Fn(&iced_core::Theme) -> container::Style {
    move |_| container::Style {
        background: Some(Background::Color(theme.card_bg)),
        text_color: Some(theme.fg),
        border: Border {
            color: mix(
                theme.bg,
                theme.border,
                if theme.is_light() { 0.46 } else { 0.38 },
            ),
            width: 1.0,
            radius: 12.0.into(),
        },
        shadow: Shadow {
            color: Color::from_rgba(0.0, 0.0, 0.0, if theme.is_light() { 0.06 } else { 0.22 }),
            offset: Vector::new(0.0, 2.0),
            blur_radius: 10.0,
        },
        ..Default::default()
    }
}

pub fn history_well(theme: AppTheme) -> impl Fn(&iced_core::Theme) -> container::Style {
    move |_| container::Style {
        background: Some(Background::Color(mix(theme.card_bg, theme.bg, 0.38))),
        border: Border {
            radius: 8.0.into(),
            ..Default::default()
        },
        ..Default::default()
    }
}

pub fn segmented_track(theme: AppTheme) -> impl Fn(&iced_core::Theme) -> container::Style {
    move |_| container::Style {
        background: Some(Background::Color(theme.card_bg)),
        border: Border {
            color: theme.grid_line(),
            width: 1.0,
            radius: 8.0.into(),
        },
        ..Default::default()
    }
}

pub fn base_row_card(
    theme: AppTheme,
    active: bool,
) -> impl Fn(&iced_core::Theme) -> container::Style {
    move |_| container::Style {
        background: Some(Background::Color(if active {
            theme.selected_tint()
        } else {
            mix(theme.card_bg, theme.bg, 0.35)
        })),
        text_color: Some(theme.fg),
        border: Border {
            color: if active {
                mix(theme.card_bg, theme.accent, 0.60)
            } else {
                Color::TRANSPARENT
            },
            width: if active { 1.0 } else { 0.0 },
            radius: 6.0.into(),
        },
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

pub fn tooltip<'a, Message: 'a>(
    theme: AppTheme,
    content: impl Into<Element<'a, Message>>,
    label: impl Into<String>,
    position: iced_widget::tooltip::Position,
) -> Element<'a, Message> {
    let tip_box = container(text(label.into()).size(12).color(theme.fg))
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

pub fn toast_card(
    theme: AppTheme,
    kind: ToastKind,
) -> impl Fn(&iced_core::Theme) -> container::Style {
    let accent = match kind {
        ToastKind::Info => theme.accent,
        ToastKind::Success => theme.success,
        ToastKind::Error => theme.danger,
    };
    move |_| container::Style {
        background: Some(Background::Color(mix(theme.card_bg, accent, 0.16))),
        text_color: Some(theme.fg),
        border: Border {
            color: mix(theme.card_bg, accent, 0.58),
            width: 1.0,
            radius: 8.0.into(),
        },
        shadow: Shadow {
            color: Color::from_rgba(0.0, 0.0, 0.0, 0.35),
            offset: Vector::new(0.0, 4.0),
            blur_radius: 12.0,
        },
        ..Default::default()
    }
}

pub fn toast_dismiss_button(
    theme: AppTheme,
) -> impl Fn(&iced_core::Theme, button::Status) -> button::Style {
    move |_, status| button::Style {
        background: match status {
            button::Status::Hovered => Some(Background::Color(mix(theme.card_bg, theme.fg, 0.08))),
            button::Status::Pressed => Some(Background::Color(mix(theme.card_bg, theme.fg, 0.14))),
            _ => None,
        },
        text_color: theme.fg,
        border: Border {
            radius: 7.0.into(),
            ..Default::default()
        },
        ..Default::default()
    }
}

pub fn segment_button(
    theme: AppTheme,
    selected: bool,
) -> impl Fn(&iced_core::Theme, button::Status) -> button::Style {
    move |_, status| {
        let (bg, fg) = if selected {
            let fill = match status {
                button::Status::Hovered => theme.accent_hover,
                button::Status::Pressed => mix(theme.accent, theme.bg, 0.14),
                _ => theme.accent,
            };
            (Some(Background::Color(fill)), contrasting_fg(fill))
        } else {
            let (fill, text_col) = match status {
                button::Status::Hovered => (Some(Background::Color(theme.card_hover)), theme.fg),
                button::Status::Pressed => (
                    Some(Background::Color(mix(theme.card_bg, theme.accent, 0.18))),
                    theme.fg,
                ),
                _ => (None, mix(theme.fg, theme.fg_muted, 0.40)),
            };
            (fill, text_col)
        };
        button::Style {
            background: bg,
            text_color: fg,
            border: Border {
                radius: 6.0.into(),
                ..Default::default()
            },
            ..Default::default()
        }
    }
}

pub fn header_pill_button(
    theme: AppTheme,
    highlighted: bool,
) -> impl Fn(&iced_core::Theme, button::Status) -> button::Style {
    move |_, status| {
        let (bg, fg, border_col) = if highlighted {
            let fill = match status {
                button::Status::Hovered => mix(theme.chrome_bg(), theme.accent, 0.32),
                button::Status::Pressed => mix(theme.chrome_bg(), theme.accent, 0.42),
                _ => mix(theme.chrome_bg(), theme.accent, 0.22),
            };
            (
                fill,
                theme.accent,
                mix(theme.chrome_bg(), theme.accent, 0.52),
            )
        } else {
            let fill = match status {
                button::Status::Hovered => theme.card_hover,
                button::Status::Pressed => mix(theme.card_hover, theme.accent, 0.18),
                _ => theme.card_bg,
            };
            (fill, theme.fg, theme.grid_line())
        };
        button::Style {
            background: Some(Background::Color(bg)),
            text_color: fg,
            border: Border {
                color: border_col,
                width: 1.0,
                radius: 6.0.into(),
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
        let base_bg = if active {
            Some(Background::Color(mix(
                theme.chrome_bg(),
                theme.accent,
                0.22,
            )))
        } else {
            None
        };
        let background = match status {
            button::Status::Active => base_bg,
            button::Status::Hovered => Some(Background::Color(if active {
                mix(theme.chrome_bg(), theme.accent, 0.32)
            } else {
                theme.card_hover
            })),
            button::Status::Pressed => Some(Background::Color(mix(
                theme.chrome_bg(),
                theme.accent,
                0.38,
            ))),
            button::Status::Disabled => None,
        };
        button::Style {
            background,
            text_color: if matches!(status, button::Status::Disabled) {
                theme.muted_fg()
            } else if active {
                theme.accent
            } else {
                theme.fg
            },
            border: Border {
                color: if active {
                    mix(theme.chrome_bg(), theme.accent, 0.45)
                } else {
                    Color::TRANSPARENT
                },
                width: if active { 1.0 } else { 0.0 },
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
        let (background, text_color) = match status {
            button::Status::Active => (None, theme.fg_muted),
            button::Status::Hovered => (
                Some(Background::Color(mix(
                    theme.chrome_bg(),
                    theme.danger,
                    0.24,
                ))),
                theme.danger,
            ),
            button::Status::Pressed => (
                Some(Background::Color(mix(
                    theme.chrome_bg(),
                    theme.danger,
                    0.36,
                ))),
                theme.danger,
            ),
            button::Status::Disabled => (None, theme.muted_fg()),
        };
        button::Style {
            background,
            text_color,
            border: Border {
                radius: 7.0.into(),
                ..Default::default()
            },
            ..Default::default()
        }
    }
}

pub fn keypad_button(
    theme: AppTheme,
    kind: KeyKind,
) -> impl Fn(&iced_core::Theme, button::Status) -> button::Style {
    move |_, status| {
        if matches!(status, button::Status::Disabled) {
            return button::Style {
                background: Some(Background::Color(mix(theme.bg, theme.card_bg, 0.45))),
                text_color: mix(theme.bg, theme.fg_muted, 0.28),
                border: Border {
                    color: mix(theme.bg, theme.border, 0.14),
                    width: 1.0,
                    radius: 9.0.into(),
                },
                ..Default::default()
            };
        }

        let rest_hairline = mix(
            theme.bg,
            theme.border,
            if theme.is_light() { 0.30 } else { 0.22 },
        );
        let hover_hairline = mix(rest_hairline, theme.accent, 0.38);
        let press_hairline = mix(rest_hairline, theme.accent, 0.58);

        let (bg, fg, border_col) = match kind {
            KeyKind::Digit => match status {
                button::Status::Active => (theme.digit_key_bg(), theme.fg, rest_hairline),
                button::Status::Hovered => (theme.digit_key_hover(), theme.fg, hover_hairline),
                button::Status::Pressed => (
                    mix(theme.digit_key_hover(), theme.accent, 0.16),
                    theme.fg,
                    press_hairline,
                ),
                button::Status::Disabled => unreachable!(),
            },
            KeyKind::Operator => {
                let op_rest = mix(theme.card_bg, theme.secondary, 0.28);
                match status {
                    button::Status::Active => (theme.operator_key_bg(), theme.fg, op_rest),
                    button::Status::Hovered => (
                        theme.operator_key_hover(),
                        theme.fg,
                        mix(op_rest, theme.accent, 0.42),
                    ),
                    button::Status::Pressed => (
                        mix(theme.operator_key_hover(), theme.accent, 0.20),
                        theme.fg,
                        press_hairline,
                    ),
                    button::Status::Disabled => unreachable!(),
                }
            }
            KeyKind::Function => match status {
                button::Status::Active => (theme.function_key_bg(), theme.fg, rest_hairline),
                button::Status::Hovered => (theme.function_key_hover(), theme.fg, hover_hairline),
                button::Status::Pressed => (
                    mix(theme.function_key_hover(), theme.accent, 0.18),
                    theme.fg,
                    press_hairline,
                ),
                button::Status::Disabled => unreachable!(),
            },
            KeyKind::Accent | KeyKind::ToggleActive => {
                let fill = match status {
                    button::Status::Active => theme.accent,
                    button::Status::Hovered => theme.accent_hover,
                    button::Status::Pressed => mix(theme.accent, theme.bg, 0.14),
                    button::Status::Disabled => unreachable!(),
                };
                (fill, contrasting_fg(fill), fill)
            }
            KeyKind::Clear => match status {
                button::Status::Active => (
                    mix(
                        theme.card_bg,
                        theme.danger,
                        if theme.is_light() { 0.15 } else { 0.16 },
                    ),
                    if theme.is_light() {
                        mix(theme.danger_bg, Color::BLACK, 0.10)
                    } else {
                        theme.danger
                    },
                    mix(theme.card_bg, theme.danger, 0.36),
                ),
                button::Status::Hovered => (
                    mix(
                        theme.card_bg,
                        theme.danger,
                        if theme.is_light() { 0.24 } else { 0.26 },
                    ),
                    if theme.is_light() {
                        theme.danger_bg
                    } else {
                        theme.danger_fg
                    },
                    mix(theme.card_bg, theme.danger, 0.62),
                ),
                button::Status::Pressed => {
                    (theme.danger, contrasting_fg(theme.danger), theme.danger)
                }
                button::Status::Disabled => unreachable!(),
            },
        };

        button::Style {
            background: Some(Background::Color(bg)),
            text_color: fg,
            border: Border {
                color: border_col,
                width: 1.0,
                radius: 9.0.into(),
            },
            ..Default::default()
        }
    }
}

pub fn base_label_button(
    theme: AppTheme,
    active: bool,
) -> impl Fn(&iced_core::Theme, button::Status) -> button::Style {
    move |_, status| {
        let (bg, fg) = if active {
            let fill = match status {
                button::Status::Hovered => theme.accent_hover,
                button::Status::Pressed => mix(theme.accent, theme.bg, 0.14),
                _ => theme.accent,
            };
            (Some(Background::Color(fill)), contrasting_fg(fill))
        } else {
            match status {
                button::Status::Hovered => (Some(Background::Color(theme.card_hover)), theme.fg),
                button::Status::Pressed => (
                    Some(Background::Color(mix(theme.card_bg, theme.accent, 0.20))),
                    theme.fg,
                ),
                _ => (None, theme.fg_muted),
            }
        };
        button::Style {
            background: bg,
            text_color: fg,
            border: Border {
                radius: 5.0.into(),
                ..Default::default()
            },
            ..Default::default()
        }
    }
}

pub fn subtle_inline_button(
    theme: AppTheme,
    tone: InlineTone,
) -> impl Fn(&iced_core::Theme, button::Status) -> button::Style {
    move |_, status| {
        let hovered_or_pressed =
            matches!(status, button::Status::Hovered | button::Status::Pressed);
        let background = match status {
            button::Status::Hovered => Some(Background::Color(match tone {
                InlineTone::DangerMuted => mix(theme.card_bg, theme.danger, 0.18),
                _ => theme.card_hover,
            })),
            button::Status::Pressed => Some(Background::Color(match tone {
                InlineTone::DangerMuted => mix(theme.card_bg, theme.danger, 0.28),
                _ => mix(theme.card_bg, theme.accent, 0.20),
            })),
            _ => None,
        };
        let text_color = match tone {
            InlineTone::Primary => theme.fg,
            InlineTone::Muted => {
                if hovered_or_pressed {
                    theme.fg
                } else {
                    theme.fg_muted
                }
            }
            InlineTone::Accent => {
                if hovered_or_pressed {
                    theme.accent_hover
                } else {
                    theme.accent
                }
            }
            InlineTone::DangerMuted => {
                if hovered_or_pressed {
                    theme.danger
                } else {
                    theme.fg_muted
                }
            }
        };
        button::Style {
            background,
            text_color,
            border: Border {
                radius: 5.0.into(),
                ..Default::default()
            },
            ..Default::default()
        }
    }
}

pub fn expression_input_style(
    theme: AppTheme,
) -> impl Fn(&iced_core::Theme, text_input::Status) -> text_input::Style {
    move |_, status| {
        let border_color = match status {
            text_input::Status::Hovered => mix(theme.card_bg, theme.border, 0.28),
            _ => Color::TRANSPARENT,
        };
        text_input::Style {
            background: Background::Color(Color::TRANSPARENT),
            border: Border {
                color: border_color,
                width: 1.0,
                radius: 6.0.into(),
            },
            icon: theme.fg_muted,
            placeholder: theme.muted_fg(),
            value: theme.fg,
            selection: mix(theme.card_bg, theme.accent, 0.35),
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
