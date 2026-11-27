//! Pure-Rust Iced 0.14 views for Dusky Calculator:
//! - Frameless draggable header bar with mode switcher & contextual controls
//! - Editable expression bar, live preview, collapsible history tape, and
//!   Programmer live HEX/DEC/OCT/BIN readouts
//! - Crisp Basic, Scientific, and Programmer keypads with narrow-tile reflow

use crate::engine::{CalcMode, NumBase, prog};
use crate::icons::{render_icon, render_icon_hover};
use crate::theme::AppTheme;
use crate::ui::Element;
use crate::ui::app::{CalculatorApp, Message, PreviewState};
use crate::ui::style::{self, KeyKind};
use iced_core::alignment::{Horizontal, Vertical};
use iced_core::{Alignment, Length, Padding, mouse};
use iced_widget::tooltip::Position;
use iced_widget::{
    button, column, container, mouse_area, row, scrollable, space, stack, text, text_input,
};

const KEY_GAP: f32 = 6.0;
const NARROW_REFLOW_WIDTH: f32 = 520.0;

pub fn render(app: &CalculatorApp) -> Element<'_, Message> {
    let theme = app.theme;

    let body = column![
        header_bar(app),
        container(space::horizontal())
            .width(Length::Fill)
            .height(Length::Fixed(1.0))
            .style(style::hairline_rule(theme)),
        container(
            column![display_section(app), keypad_section(app)]
                .spacing(10.0)
                .width(Length::Fill)
                .height(Length::Fill),
        )
        .padding(Padding::from([10, 12]))
        .width(Length::Fill)
        .height(Length::Fill),
    ]
    .width(Length::Fill)
    .height(Length::Fill);

    let shell = container(body)
        .width(Length::Fill)
        .height(Length::Fill)
        .style(style::root_shell(theme));

    if let Some(toast) = &app.toast {
        let icon_name = match toast.kind {
            crate::ui::ToastKind::Success => "check",
            crate::ui::ToastKind::Info => "info",
            crate::ui::ToastKind::Error => "warning",
        };
        let icon_color = match toast.kind {
            crate::ui::ToastKind::Success => theme.success,
            crate::ui::ToastKind::Info => theme.accent,
            crate::ui::ToastKind::Error => theme.danger,
        };
        let toast_pill = button(
            row![
                render_icon(icon_name, 14.0, icon_color),
                text(toast.message.as_str()).size(12).color(theme.fg),
            ]
            .spacing(6.0)
            .align_y(Alignment::Center),
        )
        .padding(Padding::from([6, 12]))
        .on_press(Message::DismissToast(toast.id))
        .style(style::toast_dismiss_button(theme));

        let toast_overlay =
            container(container(toast_pill).style(style::toast_card(theme, toast.kind)))
                .width(Length::Fill)
                .height(Length::Fill)
                .align_x(Horizontal::Center)
                .align_y(Vertical::Bottom)
                .padding(Padding {
                    top: 0.0,
                    right: 12.0,
                    bottom: 14.0,
                    left: 12.0,
                });

        stack![shell, toast_overlay].into()
    } else {
        shell.into()
    }
}

fn header_bar(app: &CalculatorApp) -> Element<'_, Message> {
    let theme = app.theme;

    let mut mode_row = row![].spacing(2.0).align_y(Alignment::Center);
    for (idx, mode) in CalcMode::ALL.iter().copied().enumerate() {
        let selected = app.mode == mode;
        let btn = button(text(mode.short_label()).size(12).font(if selected {
            style::bold_font()
        } else {
            style::regular_font()
        }))
        .padding(Padding::from([4, 9]))
        .on_press(Message::SetMode(mode))
        .style(style::segment_button(theme, selected));

        let tip = format!("{} mode [Ctrl+{}]", mode.full_label(), idx + 1);
        mode_row = mode_row.push(style::tooltip(theme, btn, tip, Position::Bottom));
    }

    let mode_switcher = container(mode_row)
        .padding(2.0)
        .style(style::segmented_track(theme));

    // Draggable blank space in the center of the custom header bar.
    let drag_spacer = mouse_area(
        container(space::horizontal())
            .width(Length::Fill)
            .height(Length::Fixed(30.0)),
    )
    .on_press(Message::DragWindow)
    .interaction(mouse::Interaction::Grab);

    let mut right_controls = row![].spacing(4.0).align_y(Alignment::Center);

    match app.mode {
        CalcMode::Advanced => {
            let deg_btn = button(
                text(app.angle_unit.label())
                    .size(11)
                    .font(style::mono_bold_font()),
            )
            .padding(Padding::from([4, 8]))
            .on_press(Message::ToggleAngleUnit)
            .style(style::header_pill_button(theme, true));
            right_controls = right_controls.push(style::tooltip(
                theme,
                deg_btn,
                "Switch between Degrees (DEG) and Radians (RAD)",
                Position::Bottom,
            ));
        }
        CalcMode::Programmer => {
            let word_btn = button(
                text(app.word_size.label())
                    .size(11)
                    .font(style::mono_bold_font()),
            )
            .padding(Padding::from([4, 7]))
            .on_press(Message::CycleWordSize)
            .style(style::header_pill_button(theme, true));
            right_controls = right_controls.push(style::tooltip(
                theme,
                word_btn,
                "Cycle word size (64 / 32 / 16 / 8-bit)",
                Position::Bottom,
            ));

            let sign_btn = button(
                text(app.signedness.label())
                    .size(11)
                    .font(style::mono_bold_font()),
            )
            .padding(Padding::from([4, 7]))
            .on_press(Message::ToggleSignedness)
            .style(style::header_pill_button(theme, false));
            right_controls = right_controls.push(style::tooltip(
                theme,
                sign_btn,
                app.signedness.tooltip(),
                Position::Bottom,
            ));
        }
        CalcMode::Basic => {}
    }

    if app.can_undo() {
        let undo_btn = button(render_icon_hover("undo", 15.0, theme.fg_muted, theme.fg))
            .padding(Padding::from([5, 6]))
            .on_press(Message::Undo)
            .style(style::icon_button(theme, false));
        right_controls = right_controls.push(style::tooltip(
            theme,
            undo_btn,
            "Undo [Ctrl+Z]",
            Position::Bottom,
        ));
    }

    if app.can_redo() {
        let redo_btn = button(render_icon_hover("redo", 15.0, theme.fg_muted, theme.fg))
            .padding(Padding::from([5, 6]))
            .on_press(Message::Redo)
            .style(style::icon_button(theme, false));
        right_controls = right_controls.push(style::tooltip(
            theme,
            redo_btn,
            "Redo [Ctrl+Y]",
            Position::Bottom,
        ));
    }

    let hist_color = if app.history_expanded {
        theme.accent
    } else {
        theme.fg_muted
    };
    let hist_hover = if app.history_expanded {
        theme.accent_hover
    } else {
        theme.fg
    };
    let hist_btn = button(render_icon_hover("history", 15.0, hist_color, hist_hover))
        .padding(Padding::from([5, 6]))
        .on_press(Message::ToggleHistory)
        .style(style::icon_button(theme, app.history_expanded));
    right_controls = right_controls.push(style::tooltip(
        theme,
        hist_btn,
        "Toggle History [Ctrl+H]",
        Position::Bottom,
    ));

    let copy_color = if app.has_copyable_result() {
        theme.fg_muted
    } else {
        theme.muted_fg()
    };
    let copy_hover = if app.has_copyable_result() {
        theme.fg
    } else {
        copy_color
    };
    let mut copy_btn = button(render_icon_hover("copy", 15.0, copy_color, copy_hover))
        .padding(Padding::from([5, 6]))
        .style(style::icon_button(theme, false));
    if app.has_copyable_result() {
        copy_btn = copy_btn.on_press(Message::CopyResult);
    }
    right_controls = right_controls.push(style::tooltip(
        theme,
        copy_btn,
        "Copy Result [Ctrl+C / Ctrl+Shift+C]",
        Position::Bottom,
    ));

    right_controls = right_controls.push(
        container(space::vertical())
            .width(Length::Fixed(1.0))
            .height(Length::Fixed(14.0))
            .style(style::hairline_rule(theme)),
    );

    let close_msg = app
        .window_id
        .map(Message::CloseRequested)
        .unwrap_or(Message::IpcReceived(crate::IpcCommand::Toggle));
    let close_btn = button(render_icon_hover(
        "close",
        15.0,
        theme.fg_muted,
        theme.danger,
    ))
    .padding(Padding::from([5, 6]))
    .on_press(close_msg)
    .style(style::close_button(theme));
    right_controls = right_controls.push(style::tooltip(
        theme,
        close_btn,
        "Close [Ctrl+Q]",
        Position::Bottom,
    ));

    container(
        row![mode_switcher, drag_spacer, right_controls]
            .spacing(6.0)
            .align_y(Alignment::Center)
            .width(Length::Fill),
    )
    .padding(Padding::from([6, 10]))
    .width(Length::Fill)
    .style(style::header_bar(theme))
    .into()
}

fn display_section(app: &CalculatorApp) -> Element<'_, Message> {
    let theme = app.theme;
    let mut card_col = column![].spacing(6.0).width(Length::Fill);

    if app.history_expanded {
        card_col = card_col.push(history_drawer(app));
        card_col = card_col.push(
            container(space::horizontal())
                .width(Length::Fill)
                .height(Length::Fixed(1.0))
                .style(style::hairline_rule(theme)),
        );
    }

    let expr_input = text_input("0", &app.expression)
        .id(app.input_id.clone())
        .on_input(Message::ExpressionChanged)
        .on_submit(Message::Evaluate)
        .font(style::mono_font())
        .size(25)
        .padding(Padding::from([4, 6]))
        .align_x(Horizontal::Right)
        .style(style::expression_input_style(theme));

    card_col = card_col.push(expr_input);

    // Live preview / error status line.
    let preview_row: Element<'_, Message> = match &app.preview {
        PreviewState::Empty => container(text(" ").size(16))
            .width(Length::Fill)
            .align_x(Horizontal::Right)
            .padding(Padding::from([0, 6]))
            .into(),
        PreviewState::Float { display, .. } => {
            let preview_btn = button(
                text(format!("= {display}"))
                    .size(17)
                    .font(style::mono_bold_font()),
            )
            .padding(Padding::from([2, 6]))
            .on_press(Message::CopyResult)
            .style(style::subtle_inline_button(
                theme,
                style::InlineTone::Accent,
            ));
            container(style::tooltip(
                theme,
                preview_btn,
                "Click to copy result",
                Position::Left,
            ))
            .width(Length::Fill)
            .align_x(Horizontal::Right)
            .into()
        }
        PreviewState::Int { value } => {
            let formatted = prog::format_grouped(*value, app.base, app.word_size, app.signedness);
            let preview_btn = button(
                text(format!("= {formatted}"))
                    .size(16)
                    .font(style::mono_bold_font()),
            )
            .padding(Padding::from([2, 6]))
            .on_press(Message::CopyResult)
            .style(style::subtle_inline_button(
                theme,
                style::InlineTone::Accent,
            ));
            container(style::tooltip(
                theme,
                preview_btn,
                "Click to copy result",
                Position::Left,
            ))
            .width(Length::Fill)
            .align_x(Horizontal::Right)
            .into()
        }
        PreviewState::Error(msg) => container(
            text(msg.as_str())
                .size(13)
                .font(style::regular_font())
                .color(theme.danger),
        )
        .width(Length::Fill)
        .align_x(Horizontal::Right)
        .padding(Padding::from([2, 6]))
        .into(),
    };
    card_col = card_col.push(preview_row);

    if app.mode == CalcMode::Programmer {
        card_col = card_col.push(
            container(space::horizontal())
                .width(Length::Fill)
                .height(Length::Fixed(1.0))
                .style(style::hairline_rule(theme)),
        );
        card_col = card_col.push(programmer_base_strip(app));
    }

    container(card_col)
        .padding(Padding::from([10, 10]))
        .width(Length::Fill)
        .style(style::display_card(theme))
        .into()
}

fn history_drawer(app: &CalculatorApp) -> Element<'_, Message> {
    let theme = app.theme;

    let mut header = row![
        text(format!("History ({})", app.history.len()))
            .size(11)
            .font(style::bold_font())
            .color(theme.fg_muted),
        space::horizontal(),
    ]
    .align_y(Alignment::Center)
    .width(Length::Fill);

    if !app.history.is_empty() {
        let clear_btn = button(
            row![
                render_icon_hover("trash", 12.0, theme.fg_muted, theme.danger),
                text("Clear").size(11),
            ]
            .spacing(4.0)
            .align_y(Alignment::Center),
        )
        .padding(Padding::from([2, 6]))
        .on_press(Message::ClearHistory)
        .style(style::subtle_inline_button(
            theme,
            style::InlineTone::DangerMuted,
        ));
        header = header.push(clear_btn);
    }

    let list_body: Element<'_, Message> = if app.history.is_empty() {
        container(text("No calculations yet").size(12).color(theme.muted_fg()))
            .padding(Padding::from([6, 4]))
            .width(Length::Fill)
            .align_x(Horizontal::Center)
            .into()
    } else {
        let mut rows = column![].spacing(3.0).width(Length::Fill);
        for (idx, entry) in app.history.iter().enumerate() {
            let expr_btn = button(
                text(entry.expression.as_str())
                    .size(12)
                    .font(style::mono_font()),
            )
            .padding(Padding::from([3, 6]))
            .on_press(Message::ReuseHistoryExpr(idx))
            .style(style::subtle_inline_button(theme, style::InlineTone::Muted));

            let res_btn = button(
                text(format!("= {}", entry.display_result))
                    .size(12)
                    .font(style::mono_bold_font()),
            )
            .padding(Padding::from([3, 6]))
            .on_press(Message::ReuseHistoryResult(idx))
            .style(style::subtle_inline_button(
                theme,
                style::InlineTone::Accent,
            ));

            rows = rows.push(
                row![
                    style::tooltip(theme, expr_btn, "Click to load expression", Position::Top),
                    space::horizontal(),
                    style::tooltip(
                        theme,
                        res_btn,
                        "Click to copy & insert result",
                        Position::Top
                    ),
                ]
                .spacing(8.0)
                .align_y(Alignment::Center)
                .width(Length::Fill),
            );
        }

        scrollable(rows)
            .height(Length::Fixed(96.0))
            .direction(scrollable::Direction::Vertical(
                scrollable::Scrollbar::new().width(5).scroller_width(5),
            ))
            .style(style::clean_scrollable(theme))
            .into()
    };

    container(column![header, list_body].spacing(4.0).width(Length::Fill))
        .padding(Padding::from([6, 6]))
        .width(Length::Fill)
        .style(style::history_well(theme))
        .into()
}

fn programmer_base_strip(app: &CalculatorApp) -> Element<'_, Message> {
    let theme = app.theme;
    let value = app.current_prog_value();
    let bases = prog::format_all_bases(value, app.word_size, app.signedness);

    let mut rows = column![].spacing(3.0).width(Length::Fill);
    for (base, grouped, _raw) in bases {
        let active = app.base == base;
        let base_btn = button(text(base.label()).size(11).font(style::mono_bold_font()))
            .width(Length::Fixed(40.0))
            .padding(Padding::from([3, 6]))
            .on_press(Message::SetBase(base))
            .style(style::base_label_button(theme, active));

        let val_text = text(grouped)
            .size(if base == NumBase::Bin { 12 } else { 13 })
            .font(if active {
                style::mono_bold_font()
            } else {
                style::mono_font()
            })
            .wrapping(text::Wrapping::WordOrGlyph);

        let val_btn = button(
            container(val_text)
                .width(Length::Fill)
                .align_x(Horizontal::Right),
        )
        .width(Length::Fill)
        .padding(Padding::from([3, 6]))
        .on_press(Message::CopyBaseValue(base))
        .style(style::subtle_inline_button(
            theme,
            if active {
                style::InlineTone::Primary
            } else {
                style::InlineTone::Muted
            },
        ));

        let base_row = container(
            row![
                style::tooltip(
                    theme,
                    base_btn,
                    format!("Switch input base to {}", base.label()),
                    Position::Right,
                ),
                style::tooltip(
                    theme,
                    val_btn,
                    format!("Click to copy {} value", base.label()),
                    Position::Left,
                ),
            ]
            .spacing(2.0)
            .align_y(Alignment::Center)
            .width(Length::Fill),
        )
        .padding(Padding::from([1, 3]))
        .width(Length::Fill)
        .style(style::base_row_card(theme, active));

        rows = rows.push(base_row);
    }

    rows.into()
}

fn keypad_section(app: &CalculatorApp) -> Element<'_, Message> {
    let narrow = app.window_size.0 < NARROW_REFLOW_WIDTH;
    match app.mode {
        CalcMode::Basic => basic_core_keypad(app.theme),
        CalcMode::Advanced => {
            if narrow {
                column![
                    container(scientific_keypad(app))
                        .width(Length::Fill)
                        .height(Length::FillPortion(4)),
                    container(basic_core_keypad(app.theme))
                        .width(Length::Fill)
                        .height(Length::FillPortion(5)),
                ]
                .spacing(KEY_GAP)
                .width(Length::Fill)
                .height(Length::Fill)
                .into()
            } else {
                row![
                    container(scientific_keypad(app))
                        .width(Length::FillPortion(4))
                        .height(Length::Fill),
                    container(basic_core_keypad(app.theme))
                        .width(Length::FillPortion(5))
                        .height(Length::Fill),
                ]
                .spacing(KEY_GAP + 2.0)
                .width(Length::Fill)
                .height(Length::Fill)
                .into()
            }
        }
        CalcMode::Programmer => {
            if narrow {
                column![
                    container(programmer_bitwise_keypad(app))
                        .width(Length::Fill)
                        .height(Length::FillPortion(4)),
                    container(programmer_numeric_keypad(app))
                        .width(Length::Fill)
                        .height(Length::FillPortion(5)),
                ]
                .spacing(KEY_GAP)
                .width(Length::Fill)
                .height(Length::Fill)
                .into()
            } else {
                row![
                    container(programmer_bitwise_keypad(app))
                        .width(Length::FillPortion(4))
                        .height(Length::Fill),
                    container(programmer_numeric_keypad(app))
                        .width(Length::FillPortion(5))
                        .height(Length::Fill),
                ]
                .spacing(KEY_GAP + 2.0)
                .width(Length::Fill)
                .height(Length::Fill)
                .into()
            }
        }
    }
}

fn key_btn<'a>(
    theme: AppTheme,
    label: &'static str,
    size: u32,
    bold: bool,
    kind: KeyKind,
    msg: Option<Message>,
    tip: Option<&'static str>,
) -> Element<'a, Message> {
    let txt = text(label).size(size).font(if bold {
        style::bold_font()
    } else {
        style::regular_font()
    });

    let mut b = button(
        container(txt)
            .width(Length::Fill)
            .height(Length::Fill)
            .align_x(Horizontal::Center)
            .align_y(Vertical::Center),
    )
    .width(Length::Fill)
    .height(Length::Fill)
    .padding(Padding::from([2, 4]))
    .style(style::keypad_button(theme, kind));

    if let Some(m) = msg {
        b = b.on_press(m);
    }

    if let Some(tip_text) = tip {
        style::tooltip(theme, b, tip_text, Position::Top)
    } else {
        b.into()
    }
}

fn icon_key_btn<'a>(
    theme: AppTheme,
    icon_name: &'static str,
    kind: KeyKind,
    msg: Message,
    tip: &'static str,
) -> Element<'a, Message> {
    let b = button(
        container(render_icon(icon_name, 18.0, theme.fg))
            .width(Length::Fill)
            .height(Length::Fill)
            .align_x(Horizontal::Center)
            .align_y(Vertical::Center),
    )
    .width(Length::Fill)
    .height(Length::Fill)
    .padding(Padding::from([2, 4]))
    .on_press(msg)
    .style(style::keypad_button(theme, kind));

    style::tooltip(theme, b, tip, Position::Top)
}

/// Core 5×5 keypad shared by Basic and Scientific modes (with a 2-row tall `=` button).
fn basic_core_keypad<'a>(theme: AppTheme) -> Element<'a, Message> {
    let row0 = row![
        key_btn(
            theme,
            "C",
            16,
            true,
            KeyKind::Clear,
            Some(Message::ClearAll),
            Some("Clear [Escape]")
        ),
        key_btn(
            theme,
            "x²",
            15,
            false,
            KeyKind::Function,
            Some(Message::InsertPostfix("²")),
            Some("Square")
        ),
        key_btn(
            theme,
            "√",
            17,
            false,
            KeyKind::Function,
            Some(Message::InsertFunction("√(")),
            Some("Square Root [Ctrl+R]")
        ),
        key_btn(
            theme,
            "mod",
            13,
            false,
            KeyKind::Operator,
            Some(Message::InsertOperator(" mod ")),
            Some("Modulo")
        ),
        icon_key_btn(
            theme,
            "backspace",
            KeyKind::Function,
            Message::Backspace,
            "Backspace"
        ),
    ]
    .spacing(KEY_GAP)
    .width(Length::Fill)
    .height(Length::Fill);

    let row1 = row![
        key_btn(
            theme,
            "7",
            18,
            true,
            KeyKind::Digit,
            Some(Message::InsertDigit("7")),
            None
        ),
        key_btn(
            theme,
            "8",
            18,
            true,
            KeyKind::Digit,
            Some(Message::InsertDigit("8")),
            None
        ),
        key_btn(
            theme,
            "9",
            18,
            true,
            KeyKind::Digit,
            Some(Message::InsertDigit("9")),
            None
        ),
        key_btn(
            theme,
            "÷",
            20,
            true,
            KeyKind::Operator,
            Some(Message::InsertOperator(" ÷ ")),
            Some("Divide [/]")
        ),
        key_btn(
            theme,
            "%",
            16,
            false,
            KeyKind::Function,
            Some(Message::InsertPostfix("%")),
            Some("Percentage [%]")
        ),
    ]
    .spacing(KEY_GAP)
    .width(Length::Fill)
    .height(Length::Fill);

    let row2 = row![
        key_btn(
            theme,
            "4",
            18,
            true,
            KeyKind::Digit,
            Some(Message::InsertDigit("4")),
            None
        ),
        key_btn(
            theme,
            "5",
            18,
            true,
            KeyKind::Digit,
            Some(Message::InsertDigit("5")),
            None
        ),
        key_btn(
            theme,
            "6",
            18,
            true,
            KeyKind::Digit,
            Some(Message::InsertDigit("6")),
            None
        ),
        key_btn(
            theme,
            "×",
            20,
            true,
            KeyKind::Operator,
            Some(Message::InsertOperator(" × ")),
            Some("Multiply [*]")
        ),
        key_btn(
            theme,
            "( )",
            15,
            false,
            KeyKind::Function,
            Some(Message::InsertParens),
            Some("Smart Parentheses [()]")
        ),
    ]
    .spacing(KEY_GAP)
    .width(Length::Fill)
    .height(Length::Fill);

    let row3_left = row![
        key_btn(
            theme,
            "1",
            18,
            true,
            KeyKind::Digit,
            Some(Message::InsertDigit("1")),
            None
        ),
        key_btn(
            theme,
            "2",
            18,
            true,
            KeyKind::Digit,
            Some(Message::InsertDigit("2")),
            None
        ),
        key_btn(
            theme,
            "3",
            18,
            true,
            KeyKind::Digit,
            Some(Message::InsertDigit("3")),
            None
        ),
        key_btn(
            theme,
            "−",
            20,
            true,
            KeyKind::Operator,
            Some(Message::InsertOperator(" − ")),
            Some("Subtract [-]")
        ),
    ]
    .spacing(KEY_GAP)
    .width(Length::Fill)
    .height(Length::Fill);

    let row4_left = row![
        key_btn(
            theme,
            "0",
            18,
            true,
            KeyKind::Digit,
            Some(Message::InsertDigit("0")),
            None
        ),
        key_btn(
            theme,
            ".",
            20,
            true,
            KeyKind::Digit,
            Some(Message::InsertDigit(".")),
            Some("Decimal Point [.]")
        ),
        key_btn(
            theme,
            "π",
            17,
            false,
            KeyKind::Function,
            Some(Message::InsertConstant("π")),
            Some("Pi [Ctrl+P]")
        ),
        key_btn(
            theme,
            "+",
            20,
            true,
            KeyKind::Operator,
            Some(Message::InsertOperator(" + ")),
            Some("Add [+]")
        ),
    ]
    .spacing(KEY_GAP)
    .width(Length::Fill)
    .height(Length::Fill);

    let bottom_two_rows = row![
        column![row3_left, row4_left]
            .spacing(KEY_GAP)
            .width(Length::FillPortion(4))
            .height(Length::Fill),
        container(key_btn(
            theme,
            "=",
            22,
            true,
            KeyKind::Accent,
            Some(Message::Evaluate),
            Some("Evaluate [Enter / =]"),
        ))
        .width(Length::FillPortion(1))
        .height(Length::Fill),
    ]
    .spacing(KEY_GAP)
    .width(Length::Fill)
    .height(Length::FillPortion(2));

    column![
        container(row0)
            .width(Length::Fill)
            .height(Length::FillPortion(1)),
        container(row1)
            .width(Length::Fill)
            .height(Length::FillPortion(1)),
        container(row2)
            .width(Length::Fill)
            .height(Length::FillPortion(1)),
        bottom_two_rows,
    ]
    .spacing(KEY_GAP)
    .width(Length::Fill)
    .height(Length::Fill)
    .into()
}

/// Focused 4×5 scientific keypad with `2nd` inverse-function shift layer.
fn scientific_keypad(app: &CalculatorApp) -> Element<'_, Message> {
    let theme = app.theme;
    let inv = app.second_fn;
    let inv_kind = if inv {
        KeyKind::ToggleActive
    } else {
        KeyKind::Function
    };
    let shifted_kind = if inv {
        KeyKind::Operator
    } else {
        KeyKind::Function
    };

    let row0 = row![
        key_btn(
            theme,
            "2nd",
            13,
            true,
            inv_kind,
            Some(Message::ToggleSecondFn),
            Some("Toggle Inverse Functions")
        ),
        if inv {
            key_btn(
                theme,
                "cbrt",
                13,
                false,
                shifted_kind,
                Some(Message::InsertFunction("cbrt(")),
                Some("Cube Root"),
            )
        } else {
            key_btn(
                theme,
                "x^y",
                14,
                false,
                KeyKind::Function,
                Some(Message::InsertOperator("^")),
                Some("Power [^]"),
            )
        },
        if inv {
            key_btn(
                theme,
                "10^x",
                13,
                false,
                shifted_kind,
                Some(Message::InsertFunction("10^(")),
                Some("Base-10 Exponential"),
            )
        } else {
            key_btn(
                theme,
                "1/x",
                13,
                false,
                KeyKind::Function,
                Some(Message::InsertReciprocal),
                Some("Reciprocal"),
            )
        },
        key_btn(
            theme,
            "x!",
            14,
            false,
            KeyKind::Function,
            Some(Message::InsertPostfix("!")),
            Some("Factorial [!]")
        ),
    ]
    .spacing(KEY_GAP)
    .width(Length::Fill)
    .height(Length::Fill);

    let row1 = row![
        if inv {
            key_btn(
                theme,
                "asin",
                13,
                false,
                shifted_kind,
                Some(Message::InsertFunction("asin(")),
                Some("Inverse Sine"),
            )
        } else {
            key_btn(
                theme,
                "sin",
                14,
                false,
                KeyKind::Function,
                Some(Message::InsertFunction("sin(")),
                Some("Sine"),
            )
        },
        if inv {
            key_btn(
                theme,
                "acos",
                13,
                false,
                shifted_kind,
                Some(Message::InsertFunction("acos(")),
                Some("Inverse Cosine"),
            )
        } else {
            key_btn(
                theme,
                "cos",
                14,
                false,
                KeyKind::Function,
                Some(Message::InsertFunction("cos(")),
                Some("Cosine"),
            )
        },
        if inv {
            key_btn(
                theme,
                "atan",
                13,
                false,
                shifted_kind,
                Some(Message::InsertFunction("atan(")),
                Some("Inverse Tangent"),
            )
        } else {
            key_btn(
                theme,
                "tan",
                14,
                false,
                KeyKind::Function,
                Some(Message::InsertFunction("tan(")),
                Some("Tangent"),
            )
        },
        key_btn(
            theme,
            "|x|",
            14,
            false,
            KeyKind::Function,
            Some(Message::InsertAbs),
            Some("Absolute Value")
        ),
    ]
    .spacing(KEY_GAP)
    .width(Length::Fill)
    .height(Length::Fill);

    let row2 = row![
        if inv {
            key_btn(
                theme,
                "asinh",
                12,
                false,
                shifted_kind,
                Some(Message::InsertFunction("asinh(")),
                Some("Inverse Hyperbolic Sine"),
            )
        } else {
            key_btn(
                theme,
                "sinh",
                13,
                false,
                KeyKind::Function,
                Some(Message::InsertFunction("sinh(")),
                Some("Hyperbolic Sine"),
            )
        },
        if inv {
            key_btn(
                theme,
                "acosh",
                12,
                false,
                shifted_kind,
                Some(Message::InsertFunction("acosh(")),
                Some("Inverse Hyperbolic Cosine"),
            )
        } else {
            key_btn(
                theme,
                "cosh",
                13,
                false,
                KeyKind::Function,
                Some(Message::InsertFunction("cosh(")),
                Some("Hyperbolic Cosine"),
            )
        },
        if inv {
            key_btn(
                theme,
                "atanh",
                12,
                false,
                shifted_kind,
                Some(Message::InsertFunction("atanh(")),
                Some("Inverse Hyperbolic Tangent"),
            )
        } else {
            key_btn(
                theme,
                "tanh",
                13,
                false,
                KeyKind::Function,
                Some(Message::InsertFunction("tanh(")),
                Some("Hyperbolic Tangent"),
            )
        },
        if inv {
            key_btn(
                theme,
                "log2",
                13,
                false,
                shifted_kind,
                Some(Message::InsertFunction("log2(")),
                Some("Binary Logarithm"),
            )
        } else {
            key_btn(
                theme,
                "log",
                14,
                false,
                KeyKind::Function,
                Some(Message::InsertFunction("log(")),
                Some("Base-10 Logarithm"),
            )
        },
    ]
    .spacing(KEY_GAP)
    .width(Length::Fill)
    .height(Length::Fill);

    let row3 = row![
        if inv {
            key_btn(
                theme,
                "e^x",
                14,
                false,
                shifted_kind,
                Some(Message::InsertFunction("exp(")),
                Some("Natural Exponential"),
            )
        } else {
            key_btn(
                theme,
                "ln",
                14,
                false,
                KeyKind::Function,
                Some(Message::InsertFunction("ln(")),
                Some("Natural Logarithm"),
            )
        },
        key_btn(
            theme,
            "(",
            16,
            false,
            KeyKind::Function,
            Some(Message::InsertFunction("(")),
            Some("Open Parenthesis")
        ),
        key_btn(
            theme,
            ")",
            16,
            false,
            KeyKind::Function,
            Some(Message::InsertPostfix(")")),
            Some("Close Parenthesis")
        ),
        key_btn(
            theme,
            "±",
            17,
            false,
            KeyKind::Function,
            Some(Message::ToggleSign),
            Some("Negate Sign")
        ),
    ]
    .spacing(KEY_GAP)
    .width(Length::Fill)
    .height(Length::Fill);

    let row4 = row![
        key_btn(
            theme,
            app.angle_unit.label(),
            13,
            true,
            KeyKind::Operator,
            Some(Message::ToggleAngleUnit),
            Some("Toggle Degrees / Radians"),
        ),
        key_btn(
            theme,
            "e",
            16,
            false,
            KeyKind::Function,
            Some(Message::InsertConstant("e")),
            Some("Euler's Number")
        ),
        if inv {
            key_btn(
                theme,
                "2^x",
                13,
                false,
                shifted_kind,
                Some(Message::InsertFunction("2^(")),
                Some("Base-2 Exponential"),
            )
        } else {
            key_btn(
                theme,
                "x³",
                15,
                false,
                KeyKind::Function,
                Some(Message::InsertPostfix("³")),
                Some("Cube"),
            )
        },
        key_btn(
            theme,
            "ans",
            13,
            false,
            KeyKind::Function,
            Some(Message::InsertConstant("ans")),
            Some("Previous Answer")
        ),
    ]
    .spacing(KEY_GAP)
    .width(Length::Fill)
    .height(Length::Fill);

    column![row0, row1, row2, row3, row4]
        .spacing(KEY_GAP)
        .width(Length::Fill)
        .height(Length::Fill)
        .into()
}

fn prog_digit_btn<'a>(
    theme: AppTheme,
    base: NumBase,
    digit_val: u32,
    label: &'static str,
) -> Element<'a, Message> {
    let enabled = base.allows_digit(digit_val);
    key_btn(
        theme,
        label,
        16,
        true,
        KeyKind::Digit,
        enabled.then_some(Message::InsertDigit(label)),
        None,
    )
}

/// Left 4×5 Programmer panel: bitwise operators + hex digits A–F.
fn programmer_bitwise_keypad(app: &CalculatorApp) -> Element<'_, Message> {
    let theme = app.theme;
    let base = app.base;

    let row0 = row![
        key_btn(
            theme,
            "AND",
            13,
            true,
            KeyKind::Operator,
            Some(Message::InsertOperator(" AND ")),
            Some("Bitwise AND [&]")
        ),
        key_btn(
            theme,
            "OR",
            13,
            true,
            KeyKind::Operator,
            Some(Message::InsertOperator(" OR ")),
            Some("Bitwise OR [|]")
        ),
        key_btn(
            theme,
            "XOR",
            13,
            true,
            KeyKind::Operator,
            Some(Message::InsertOperator(" XOR ")),
            Some("Bitwise XOR [^]")
        ),
        key_btn(
            theme,
            "NOT",
            13,
            true,
            KeyKind::Operator,
            Some(Message::InsertFunction("NOT ")),
            Some("Bitwise NOT [~]")
        ),
    ]
    .spacing(KEY_GAP)
    .width(Length::Fill)
    .height(Length::Fill);

    let row1 = row![
        key_btn(
            theme,
            "<<",
            14,
            true,
            KeyKind::Operator,
            Some(Message::InsertOperator(" << ")),
            Some("Left Shift [<<]")
        ),
        key_btn(
            theme,
            ">>",
            14,
            true,
            KeyKind::Operator,
            Some(Message::InsertOperator(" >> ")),
            Some("Right Shift [>>]")
        ),
        key_btn(
            theme,
            "MOD",
            13,
            false,
            KeyKind::Operator,
            Some(Message::InsertOperator(" MOD ")),
            Some("Integer Modulo [%]")
        ),
        key_btn(
            theme,
            "±",
            17,
            false,
            KeyKind::Function,
            Some(Message::ToggleSign),
            Some("Two's Complement Negate")
        ),
    ]
    .spacing(KEY_GAP)
    .width(Length::Fill)
    .height(Length::Fill);

    let row2 = row![
        prog_digit_btn(theme, base, 10, "A"),
        prog_digit_btn(theme, base, 11, "B"),
        key_btn(
            theme,
            "(",
            16,
            false,
            KeyKind::Function,
            Some(Message::InsertFunction("(")),
            Some("Open Parenthesis")
        ),
        key_btn(
            theme,
            ")",
            16,
            false,
            KeyKind::Function,
            Some(Message::InsertPostfix(")")),
            Some("Close Parenthesis")
        ),
    ]
    .spacing(KEY_GAP)
    .width(Length::Fill)
    .height(Length::Fill);

    let row3 = row![
        prog_digit_btn(theme, base, 12, "C"),
        prog_digit_btn(theme, base, 13, "D"),
        key_btn(
            theme,
            app.word_size.label(),
            12,
            true,
            KeyKind::Function,
            Some(Message::CycleWordSize),
            Some("Cycle Word Size (64 / 32 / 16 / 8-bit)"),
        ),
        key_btn(
            theme,
            app.signedness.label(),
            12,
            true,
            KeyKind::Function,
            Some(Message::ToggleSignedness),
            Some("Toggle Signed / Unsigned"),
        ),
    ]
    .spacing(KEY_GAP)
    .width(Length::Fill)
    .height(Length::Fill);

    let row4 = row![
        prog_digit_btn(theme, base, 14, "E"),
        prog_digit_btn(theme, base, 15, "F"),
        key_btn(
            theme,
            "0x",
            13,
            false,
            KeyKind::Function,
            Some(Message::InsertConstant("0x")),
            Some("Hex Literal Prefix")
        ),
        key_btn(
            theme,
            "0b",
            13,
            false,
            KeyKind::Function,
            Some(Message::InsertConstant("0b")),
            Some("Binary Literal Prefix")
        ),
    ]
    .spacing(KEY_GAP)
    .width(Length::Fill)
    .height(Length::Fill);

    column![row0, row1, row2, row3, row4]
        .spacing(KEY_GAP)
        .width(Length::Fill)
        .height(Length::Fill)
        .into()
}

/// Right 5×5 Programmer panel: base-gated digits 0–9, arithmetic operators, and tall `=`.
fn programmer_numeric_keypad(app: &CalculatorApp) -> Element<'_, Message> {
    let theme = app.theme;
    let base = app.base;

    let row0 = row![
        key_btn(
            theme,
            "C",
            16,
            true,
            KeyKind::Clear,
            Some(Message::ClearAll),
            Some("Clear [Escape]")
        ),
        key_btn(
            theme,
            "ANS",
            12,
            false,
            KeyKind::Function,
            Some(Message::InsertConstant("ANS")),
            Some("Previous Answer")
        ),
        key_btn(
            theme,
            "( )",
            14,
            false,
            KeyKind::Function,
            Some(Message::InsertParens),
            Some("Smart Parentheses [()]")
        ),
        key_btn(
            theme,
            "÷",
            20,
            true,
            KeyKind::Operator,
            Some(Message::InsertOperator(" ÷ ")),
            Some("Integer Divide [/]")
        ),
        icon_key_btn(
            theme,
            "backspace",
            KeyKind::Function,
            Message::Backspace,
            "Backspace"
        ),
    ]
    .spacing(KEY_GAP)
    .width(Length::Fill)
    .height(Length::Fill);

    let row1 = row![
        prog_digit_btn(theme, base, 7, "7"),
        prog_digit_btn(theme, base, 8, "8"),
        prog_digit_btn(theme, base, 9, "9"),
        key_btn(
            theme,
            "×",
            20,
            true,
            KeyKind::Operator,
            Some(Message::InsertOperator(" × ")),
            Some("Multiply [*]")
        ),
        key_btn(
            theme,
            "HEX",
            12,
            base == NumBase::Hex,
            if base == NumBase::Hex {
                KeyKind::ToggleActive
            } else {
                KeyKind::Function
            },
            Some(Message::SetBase(NumBase::Hex)),
            Some("Hexadecimal Input"),
        ),
    ]
    .spacing(KEY_GAP)
    .width(Length::Fill)
    .height(Length::Fill);

    let row2 = row![
        prog_digit_btn(theme, base, 4, "4"),
        prog_digit_btn(theme, base, 5, "5"),
        prog_digit_btn(theme, base, 6, "6"),
        key_btn(
            theme,
            "−",
            20,
            true,
            KeyKind::Operator,
            Some(Message::InsertOperator(" - ")),
            Some("Subtract [-]")
        ),
        key_btn(
            theme,
            "DEC",
            12,
            base == NumBase::Dec,
            if base == NumBase::Dec {
                KeyKind::ToggleActive
            } else {
                KeyKind::Function
            },
            Some(Message::SetBase(NumBase::Dec)),
            Some("Decimal Input"),
        ),
    ]
    .spacing(KEY_GAP)
    .width(Length::Fill)
    .height(Length::Fill);

    let row3_left = row![
        prog_digit_btn(theme, base, 1, "1"),
        prog_digit_btn(theme, base, 2, "2"),
        prog_digit_btn(theme, base, 3, "3"),
        key_btn(
            theme,
            "+",
            20,
            true,
            KeyKind::Operator,
            Some(Message::InsertOperator(" + ")),
            Some("Add [+]")
        ),
    ]
    .spacing(KEY_GAP)
    .width(Length::Fill)
    .height(Length::Fill);

    let row4_left = row![
        container(prog_digit_btn(theme, base, 0, "0"))
            .width(Length::FillPortion(2))
            .height(Length::Fill),
        container(key_btn(
            theme,
            "OCT",
            12,
            base == NumBase::Oct,
            if base == NumBase::Oct {
                KeyKind::ToggleActive
            } else {
                KeyKind::Function
            },
            Some(Message::SetBase(NumBase::Oct)),
            Some("Octal Input"),
        ))
        .width(Length::FillPortion(1))
        .height(Length::Fill),
        container(key_btn(
            theme,
            "BIN",
            12,
            base == NumBase::Bin,
            if base == NumBase::Bin {
                KeyKind::ToggleActive
            } else {
                KeyKind::Function
            },
            Some(Message::SetBase(NumBase::Bin)),
            Some("Binary Input"),
        ))
        .width(Length::FillPortion(1))
        .height(Length::Fill),
    ]
    .spacing(KEY_GAP)
    .width(Length::Fill)
    .height(Length::Fill);

    let bottom_two_rows = row![
        column![row3_left, row4_left]
            .spacing(KEY_GAP)
            .width(Length::FillPortion(4))
            .height(Length::Fill),
        container(key_btn(
            theme,
            "=",
            22,
            true,
            KeyKind::Accent,
            Some(Message::Evaluate),
            Some("Evaluate [Enter / =]"),
        ))
        .width(Length::FillPortion(1))
        .height(Length::Fill),
    ]
    .spacing(KEY_GAP)
    .width(Length::Fill)
    .height(Length::FillPortion(2));

    column![
        container(row0)
            .width(Length::Fill)
            .height(Length::FillPortion(1)),
        container(row1)
            .width(Length::Fill)
            .height(Length::FillPortion(1)),
        container(row2)
            .width(Length::Fill)
            .height(Length::FillPortion(1)),
        bottom_two_rows,
    ]
    .spacing(KEY_GAP)
    .width(Length::Fill)
    .height(Length::Fill)
    .into()
}
