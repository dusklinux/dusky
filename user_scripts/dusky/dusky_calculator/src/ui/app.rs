//! Application state machine, Iced 0.14 update/subscription loop, keyboard/numpad
//! bindings, clipboard integration, and IPC handling for Dusky Calculator.

use crate::engine::float;
use crate::engine::prog::{self, ProgConfig};
use crate::engine::{AngleUnit, CalcMode, HistoryEntry, NumBase, Signedness, WordSize};
use crate::state::{self, PersistedState};
use crate::theme::{AppTheme, ThemeStamp};
use crate::ui::{Element, ToastKind, view};
use crate::{
    BASIC_DEFAULT_HEIGHT, BASIC_DEFAULT_WIDTH, IpcCommand, LaunchOptions, MIN_HEIGHT,
    PROGRAMMER_DEFAULT_HEIGHT, WIDE_DEFAULT_WIDTH, default_size_for_mode,
};
use iced::keyboard::key::Named;
use iced::widget::operation;
use iced::{Event, Size, Subscription, Task, clipboard, event, keyboard, window};
use iced_futures::futures::stream;
use iced_widget::Id;
use std::time::Duration;

const MAX_HISTORY: usize = 100;
const MAX_UNDO: usize = 50;

#[derive(Debug, Clone, PartialEq)]
pub enum PreviewState {
    Empty,
    Float {
        value: f64,
        display: String,
        raw: String,
    },
    Int {
        value: u64,
    },
    Error(String),
}

#[derive(Debug, Clone)]
pub struct Toast {
    pub id: u64,
    pub message: String,
    pub kind: ToastKind,
}

#[derive(Debug, Clone)]
pub enum Message {
    ExpressionChanged(String),
    InsertDigit(&'static str),
    InsertOperator(&'static str),
    InsertConstant(&'static str),
    InsertFunction(&'static str),
    InsertPostfix(&'static str),
    InsertParens,
    InsertReciprocal,
    InsertAbs,
    ToggleSign,
    Backspace,
    ClearAll,
    Evaluate,
    Undo,
    Redo,

    SetMode(CalcMode),
    ToggleAngleUnit,
    ToggleSecondFn,
    SetBase(NumBase),
    CycleWordSize,
    ToggleSignedness,
    ToggleHistory,

    ReuseHistoryExpr(usize),
    ReuseHistoryResult(usize),
    ClearHistory,
    CopyResult,
    CopyBaseValue(NumBase),
    DismissToast(u64),

    WindowOpened(window::Id),
    WindowResized(f32, f32),
    DragWindow,
    CloseRequested(window::Id),
    TickTheme,
    KeyPressed {
        key: keyboard::Key,
        modified_key: keyboard::Key,
        modifiers: keyboard::Modifiers,
        text: Option<String>,
        captured: bool,
    },
    IpcReceived(IpcCommand),
}

pub struct CalculatorApp {
    pub theme: AppTheme,
    theme_stamp: Option<ThemeStamp>,

    pub mode: CalcMode,
    pub angle_unit: AngleUnit,
    pub second_fn: bool,
    pub base: NumBase,
    pub word_size: WordSize,
    pub signedness: Signedness,

    pub expression: String,
    pub input_id: Id,
    pub preview: PreviewState,
    pub committed_result: bool,
    pub last_float_ans: f64,
    pub last_prog_ans: u64,

    pub history: Vec<HistoryEntry>,
    pub history_expanded: bool,
    undo_stack: Vec<String>,
    redo_stack: Vec<String>,

    pub toast: Option<Toast>,
    next_toast_id: u64,

    pub window_id: Option<window::Id>,
    pub window_size: (f32, f32),
    auto_widened: bool,
}

impl CalculatorApp {
    pub fn boot(
        launch: LaunchOptions,
        persisted: PersistedState,
        init_size: (f32, f32),
    ) -> (Self, Task<Message>) {
        let (theme, theme_stamp) = AppTheme::load_with_stamp();
        let mode = launch.initial_mode.unwrap_or(persisted.mode);
        let expression = launch.initial_expression.unwrap_or_default();

        let mut app = Self {
            theme,
            theme_stamp,
            mode,
            angle_unit: persisted.angle_unit,
            second_fn: false,
            base: persisted.base,
            word_size: persisted.word_size,
            signedness: persisted.signedness,
            expression,
            input_id: Id::unique(),
            preview: PreviewState::Empty,
            committed_result: false,
            last_float_ans: 0.0,
            last_prog_ans: 0,
            history: Vec::with_capacity(32),
            history_expanded: persisted.history_expanded,
            undo_stack: Vec::with_capacity(MAX_UNDO),
            redo_stack: Vec::with_capacity(MAX_UNDO),
            toast: None,
            next_toast_id: 1,
            window_id: None,
            window_size: init_size,
            auto_widened: false,
        };
        app.recompute_preview();

        let focus_task = operation::focus(app.input_id.clone());
        (app, focus_task)
    }

    pub fn prog_config(&self) -> ProgConfig {
        ProgConfig {
            base: self.base,
            word_size: self.word_size,
            signedness: self.signedness,
        }
    }

    pub fn can_undo(&self) -> bool {
        !self.undo_stack.is_empty()
    }

    pub fn can_redo(&self) -> bool {
        !self.redo_stack.is_empty()
    }

    pub fn current_prog_value(&self) -> u64 {
        match self.preview {
            PreviewState::Int { value } => self.word_size.truncate(value),
            _ => self.word_size.truncate(self.last_prog_ans),
        }
    }

    pub fn has_copyable_result(&self) -> bool {
        match &self.preview {
            PreviewState::Float { .. } | PreviewState::Int { .. } => true,
            _ => !self.expression.trim().is_empty(),
        }
    }

    fn snapshot_for_undo(&mut self) {
        if self.undo_stack.last().map(String::as_str) == Some(self.expression.as_str()) {
            return;
        }
        if self.undo_stack.len() >= MAX_UNDO {
            self.undo_stack.remove(0);
        }
        self.undo_stack.push(self.expression.clone());
        self.redo_stack.clear();
    }

    fn recompute_preview(&mut self) {
        let trimmed = self.expression.trim();
        if trimmed.is_empty() {
            self.preview = PreviewState::Empty;
            return;
        }

        match self.mode {
            CalcMode::Basic | CalcMode::Advanced => {
                if let Some(value) =
                    float::evaluate_preview(trimmed, self.angle_unit, self.last_float_ans)
                {
                    self.preview = PreviewState::Float {
                        value,
                        display: float::format_display(value),
                        raw: float::format_raw(value),
                    };
                } else {
                    self.preview = PreviewState::Empty;
                }
            }
            CalcMode::Programmer => {
                if let Some(value) =
                    prog::evaluate_preview(trimmed, self.prog_config(), self.last_prog_ans)
                {
                    self.preview = PreviewState::Int { value };
                } else {
                    self.preview = PreviewState::Empty;
                }
            }
        }
    }

    fn persist_state(&self) {
        let payload = PersistedState {
            mode: self.mode,
            angle_unit: self.angle_unit,
            base: self.base,
            word_size: self.word_size,
            signedness: self.signedness,
            history_expanded: self.history_expanded,
            win_width: Some(self.window_size.0),
            win_height: Some(self.window_size.1),
        };
        let _ = state::save(&payload);
    }

    fn show_toast(&mut self, message: impl Into<String>, kind: ToastKind) -> Task<Message> {
        let id = self.next_toast_id;
        self.next_toast_id = self.next_toast_id.wrapping_add(1);
        self.toast = Some(Toast {
            id,
            message: message.into(),
            kind,
        });
        Task::perform(
            async move {
                futures_timer::Delay::new(Duration::from_millis(1800)).await;
                id
            },
            Message::DismissToast,
        )
    }

    fn sync_cursor_end(&self) -> Task<Message> {
        Task::batch([
            operation::focus(self.input_id.clone()),
            operation::move_cursor_to_end(self.input_id.clone()),
        ])
    }

    fn push_history(&mut self, entry: HistoryEntry) {
        if self.history.first().is_some_and(|prev| {
            prev.mode == entry.mode
                && prev.prog_base == entry.prog_base
                && prev.expression == entry.expression
                && prev.raw_result == entry.raw_result
        }) {
            return;
        }
        self.history.insert(0, entry);
        if self.history.len() > MAX_HISTORY {
            self.history.truncate(MAX_HISTORY);
        }
    }

    fn auto_close_parens(expr: &str) -> String {
        let mut open = 0usize;
        let mut close = 0usize;
        for ch in expr.chars() {
            match ch {
                '(' => open += 1,
                ')' => close += 1,
                _ => {}
            }
        }
        if open > close {
            let mut balanced = String::with_capacity(expr.len() + (open - close));
            balanced.push_str(expr);
            for _ in 0..(open - close) {
                balanced.push(')');
            }
            balanced
        } else {
            expr.to_string()
        }
    }

    fn evaluate_and_commit(&mut self) -> Task<Message> {
        let raw_expr = self.expression.trim();
        if raw_expr.is_empty() {
            return Task::none();
        }
        let expr = Self::auto_close_parens(raw_expr);

        match self.mode {
            CalcMode::Basic | CalcMode::Advanced => {
                match float::evaluate(&expr, self.angle_unit, self.last_float_ans) {
                    Ok(value) => {
                        let raw = float::format_raw(value);
                        let display = float::format_display(value);
                        self.last_float_ans = value;
                        if expr != raw {
                            self.push_history(HistoryEntry {
                                mode: self.mode,
                                prog_base: None,
                                expression: expr,
                                display_result: display.clone(),
                                raw_result: raw.clone(),
                            });
                        }
                        self.snapshot_for_undo();
                        self.expression = raw.clone();
                        self.committed_result = true;
                        self.preview = PreviewState::Float {
                            value,
                            display,
                            raw,
                        };
                        self.sync_cursor_end()
                    }
                    Err(err) => {
                        self.preview = PreviewState::Error(err.to_string());
                        Task::none()
                    }
                }
            }
            CalcMode::Programmer => {
                let cfg = self.prog_config();
                match prog::evaluate(&expr, cfg, self.last_prog_ans) {
                    Ok(value) => {
                        let raw = prog::format_raw(value, cfg.base, cfg.word_size, cfg.signedness);
                        let display =
                            prog::format_grouped(value, cfg.base, cfg.word_size, cfg.signedness);
                        self.last_prog_ans = value;
                        if expr != raw {
                            self.push_history(HistoryEntry {
                                mode: CalcMode::Programmer,
                                prog_base: Some(cfg.base),
                                expression: expr,
                                display_result: format!("{} ({})", display, cfg.base.label()),
                                raw_result: raw.clone(),
                            });
                        }
                        self.snapshot_for_undo();
                        self.expression = raw;
                        self.committed_result = true;
                        self.preview = PreviewState::Int { value };
                        self.sync_cursor_end()
                    }
                    Err(err) => {
                        self.preview = PreviewState::Error(err.to_string());
                        Task::none()
                    }
                }
            }
        }
    }

    fn switch_mode(&mut self, target: CalcMode) -> Task<Message> {
        if self.mode == target {
            return Task::none();
        }
        let prev = self.mode;
        self.mode = target;
        self.second_fn = false;

        // Carry over clean numeric values when moving between float and programmer modes.
        if prev != CalcMode::Programmer && target == CalcMode::Programmer {
            if let PreviewState::Float { value, .. } = self.preview
                && value.is_finite()
                && value.fract() == 0.0
                && value >= i64::MIN as f64
                && value <= u64::MAX as f64
            {
                let int_val = if value < 0.0 {
                    self.word_size.from_signed(value as i64)
                } else {
                    self.word_size.truncate(value as u64)
                };
                self.last_prog_ans = int_val;
                self.expression =
                    prog::format_raw(int_val, self.base, self.word_size, self.signedness);
                self.committed_result = true;
            } else if !self.expression.is_empty() {
                self.expression.clear();
                self.committed_result = false;
            }
        } else if prev == CalcMode::Programmer && target != CalcMode::Programmer {
            if let PreviewState::Int { value } = self.preview {
                let num_str =
                    prog::format_raw(value, NumBase::Dec, self.word_size, self.signedness);
                if let Ok(fval) = num_str.parse::<f64>() {
                    self.last_float_ans = fval;
                    self.expression = num_str;
                    self.committed_result = true;
                }
            } else if !self.expression.is_empty() {
                self.expression.clear();
                self.committed_result = false;
            }
        }

        self.recompute_preview();

        let resize_task = if let Some(win_id) = self.window_id {
            let (cur_w, cur_h) = self.window_size;
            match target {
                CalcMode::Basic => {
                    if self.auto_widened || (cur_w - WIDE_DEFAULT_WIDTH).abs() <= 24.0 {
                        self.auto_widened = false;
                        let next_h = cur_h.min(BASIC_DEFAULT_HEIGHT).max(MIN_HEIGHT);
                        self.window_size = (BASIC_DEFAULT_WIDTH, next_h);
                        window::resize(win_id, Size::new(BASIC_DEFAULT_WIDTH, next_h))
                    } else {
                        Task::none()
                    }
                }
                CalcMode::Advanced | CalcMode::Programmer => {
                    let (_, default_h) = default_size_for_mode(target);
                    let need_w = cur_w < 540.0;
                    let need_h =
                        target == CalcMode::Programmer && cur_h < PROGRAMMER_DEFAULT_HEIGHT - 30.0;
                    if need_w || need_h {
                        if need_w {
                            self.auto_widened = true;
                        }
                        let next_w = if need_w { WIDE_DEFAULT_WIDTH } else { cur_w };
                        let next_h = if need_h { default_h } else { cur_h };
                        self.window_size = (next_w, next_h);
                        window::resize(win_id, Size::new(next_w, next_h))
                    } else {
                        Task::none()
                    }
                }
            }
        } else {
            Task::none()
        };

        self.persist_state();
        Task::batch([resize_task, self.sync_cursor_end()])
    }

    fn copy_text(&mut self, value: String, label: &str) -> Task<Message> {
        let clip = clipboard::write(value);
        let toast = self.show_toast(label, ToastKind::Success);
        Task::batch([clip, toast])
    }

    fn toggle_sign(&mut self) {
        self.snapshot_for_undo();
        let trimmed = self.expression.trim().to_string();
        if trimmed.is_empty() {
            self.expression = "-".to_string();
            self.committed_result = false;
            self.recompute_preview();
            return;
        }

        if let Some(inner) = trimmed.strip_prefix("-(").and_then(|s| s.strip_suffix(')')) {
            self.expression = inner.to_string();
        } else if let Some(rest) = trimmed.strip_prefix('-')
            && !rest
                .chars()
                .any(|c| matches!(c, '+' | '-' | '−' | '*' | '×' | '/' | '÷' | ' '))
        {
            self.expression = rest.to_string();
        } else if !trimmed
            .chars()
            .any(|c| matches!(c, '+' | '-' | '−' | '*' | '×' | '/' | '÷' | ' '))
        {
            self.expression = format!("-{trimmed}");
        } else {
            self.expression = format!("-({trimmed})");
        }
        self.committed_result = false;
        self.recompute_preview();
    }

    fn insert_smart_parens(&mut self) {
        self.snapshot_for_undo();
        if self.committed_result {
            let prev = self.expression.trim().to_string();
            if !prev.is_empty() {
                self.expression = format!("({prev})");
                self.committed_result = false;
                self.recompute_preview();
                return;
            }
        }

        let mut unmatched: i32 = 0;
        for ch in self.expression.chars() {
            match ch {
                '(' => unmatched += 1,
                ')' => unmatched = (unmatched - 1).max(0),
                _ => {}
            }
        }

        let last_non_ws = self.expression.trim_end().chars().last();
        let ends_value = last_non_ws.is_some_and(|c| {
            c.is_ascii_digit()
                || matches!(c, ')' | '%' | '!' | '²' | '³' | 'π' | 'e')
                || (self.mode == CalcMode::Programmer && c.is_ascii_hexdigit())
                || self.expression.trim_end().ends_with("ans")
                || self.expression.trim_end().ends_with("ANS")
        });

        if unmatched > 0 && ends_value {
            self.expression.push(')');
        } else {
            self.expression.push('(');
        }
        self.committed_result = false;
        self.recompute_preview();
    }

    fn handle_key_press(
        &mut self,
        key: keyboard::Key,
        modified_key: keyboard::Key,
        modifiers: keyboard::Modifiers,
        text: Option<String>,
        captured: bool,
    ) -> Task<Message> {
        let ctrl = modifiers.control();
        let shift = modifiers.shift();

        // Global shortcuts that work regardless of text_input focus.
        if ctrl {
            let ch = match &key {
                keyboard::Key::Character(c) => Some(c.as_str().to_ascii_lowercase()),
                _ => None,
            };
            match ch.as_deref() {
                Some("q") => {
                    self.persist_state();
                    return self.window_id.map(window::close).unwrap_or_else(iced::exit);
                }
                Some("1") => return self.switch_mode(CalcMode::Basic),
                Some("2") => return self.switch_mode(CalcMode::Advanced),
                Some("3") => return self.switch_mode(CalcMode::Programmer),
                Some("h") => {
                    self.history_expanded = !self.history_expanded;
                    self.persist_state();
                    return Task::none();
                }
                Some("l") => {
                    return self.update(Message::ClearAll);
                }
                Some("z") if shift => return self.update(Message::Redo),
                Some("z") => return self.update(Message::Undo),
                Some("y") => return self.update(Message::Redo),
                Some("c") if shift || !captured => {
                    return self.update(Message::CopyResult);
                }
                Some("p") if self.mode != CalcMode::Programmer => {
                    return self.update(Message::InsertConstant("π"));
                }
                Some("r") if self.mode != CalcMode::Programmer => {
                    return self.update(Message::InsertFunction("√("));
                }
                Some("i") if self.mode != CalcMode::Programmer => {
                    return self.update(Message::InsertReciprocal);
                }
                _ => {}
            }
        }

        if matches!(key, keyboard::Key::Named(Named::Escape)) {
            return self.update(Message::ClearAll);
        }

        // Only process direct typing/editing when text_input did NOT already consume the key.
        if captured || ctrl || modifiers.alt() || modifiers.logo() {
            return Task::none();
        }

        match key {
            keyboard::Key::Named(Named::Enter) => return self.update(Message::Evaluate),
            keyboard::Key::Named(Named::Backspace) => return self.update(Message::Backspace),
            keyboard::Key::Named(Named::Delete) => return self.update(Message::ClearAll),
            _ => {}
        }

        let ch_str = text.or_else(|| match modified_key {
            keyboard::Key::Character(c) => Some(c.to_string()),
            _ => None,
        });

        let Some(raw) = ch_str else {
            return Task::none();
        };

        if raw == "=" {
            return self.update(Message::Evaluate);
        }

        if raw.len() == 1 {
            let c = raw.chars().next().unwrap();
            if self.mode == CalcMode::Programmer {
                let upper = c.to_ascii_uppercase();
                if let Some(d) = upper.to_digit(16)
                    && self.base.allows_digit(d)
                {
                    let token = match upper {
                        '0' => "0",
                        '1' => "1",
                        '2' => "2",
                        '3' => "3",
                        '4' => "4",
                        '5' => "5",
                        '6' => "6",
                        '7' => "7",
                        '8' => "8",
                        '9' => "9",
                        'A' => "A",
                        'B' => "B",
                        'C' => "C",
                        'D' => "D",
                        'E' => "E",
                        'F' => "F",
                        _ => "",
                    };
                    if !token.is_empty() {
                        return self.update(Message::InsertDigit(token));
                    }
                }
                match c {
                    '+' => return self.update(Message::InsertOperator(" + ")),
                    '-' => return self.update(Message::InsertOperator(" - ")),
                    '*' => return self.update(Message::InsertOperator(" × ")),
                    '/' => return self.update(Message::InsertOperator(" ÷ ")),
                    '%' => return self.update(Message::InsertOperator(" MOD ")),
                    '&' => return self.update(Message::InsertOperator(" AND ")),
                    '|' => return self.update(Message::InsertOperator(" OR ")),
                    '^' => return self.update(Message::InsertOperator(" XOR ")),
                    '~' => return self.update(Message::InsertFunction("NOT ")),
                    '(' => return self.update(Message::InsertFunction("(")),
                    ')' => return self.update(Message::InsertPostfix(")")),
                    _ => {}
                }
            } else {
                match c {
                    '0' => return self.update(Message::InsertDigit("0")),
                    '1' => return self.update(Message::InsertDigit("1")),
                    '2' => return self.update(Message::InsertDigit("2")),
                    '3' => return self.update(Message::InsertDigit("3")),
                    '4' => return self.update(Message::InsertDigit("4")),
                    '5' => return self.update(Message::InsertDigit("5")),
                    '6' => return self.update(Message::InsertDigit("6")),
                    '7' => return self.update(Message::InsertDigit("7")),
                    '8' => return self.update(Message::InsertDigit("8")),
                    '9' => return self.update(Message::InsertDigit("9")),
                    '.' => return self.update(Message::InsertDigit(".")),
                    '+' => return self.update(Message::InsertOperator(" + ")),
                    '-' => return self.update(Message::InsertOperator(" − ")),
                    '*' => return self.update(Message::InsertOperator(" × ")),
                    '/' => return self.update(Message::InsertOperator(" ÷ ")),
                    '^' => return self.update(Message::InsertOperator("^")),
                    '%' => return self.update(Message::InsertPostfix("%")),
                    '!' => return self.update(Message::InsertPostfix("!")),
                    '(' => return self.update(Message::InsertFunction("(")),
                    ')' => return self.update(Message::InsertPostfix(")")),
                    _ => {}
                }
            }
        }

        Task::none()
    }

    pub fn update(&mut self, message: Message) -> Task<Message> {
        match message {
            Message::ExpressionChanged(next) => {
                // Pressing `=` inside the focused text_input immediately evaluates.
                if next.len() == self.expression.len() + 1
                    && next.ends_with('=')
                    && next.starts_with(&self.expression)
                {
                    return self.evaluate_and_commit();
                }
                self.snapshot_for_undo();
                if self.committed_result
                    && let Some(added) = next.strip_prefix(&self.expression)
                    && added.chars().count() == 1
                {
                    let ch = added.chars().next().unwrap();
                    let starts_fresh = match self.mode {
                        CalcMode::Programmer => {
                            ch == '('
                                || ch
                                    .to_ascii_uppercase()
                                    .to_digit(16)
                                    .is_some_and(|d| self.base.allows_digit(d))
                        }
                        CalcMode::Basic | CalcMode::Advanced => {
                            ch.is_ascii_digit()
                                || ch == '.'
                                || ch == '('
                                || ch.is_ascii_alphabetic()
                        }
                    };
                    if starts_fresh {
                        self.expression = if ch == '.' {
                            "0.".to_string()
                        } else {
                            added.to_string()
                        };
                        self.committed_result = false;
                        self.recompute_preview();
                        return self.sync_cursor_end();
                    }
                }
                self.expression = next;
                self.committed_result = false;
                self.recompute_preview();
                Task::none()
            }
            Message::InsertDigit(token) => {
                self.snapshot_for_undo();
                if self.committed_result {
                    self.expression.clear();
                    self.committed_result = false;
                }
                if token == "." {
                    let tail = self
                        .expression
                        .rsplit(|c: char| !c.is_ascii_digit() && c != '.')
                        .next()
                        .unwrap_or("");
                    if tail.contains('.') {
                        return self.sync_cursor_end();
                    }
                    if tail.is_empty() {
                        self.expression.push_str("0.");
                    } else {
                        self.expression.push('.');
                    }
                } else {
                    self.expression.push_str(token);
                }
                self.recompute_preview();
                self.sync_cursor_end()
            }
            Message::InsertConstant(token) => {
                self.snapshot_for_undo();
                if self.committed_result {
                    self.expression.clear();
                    self.committed_result = false;
                }
                self.expression.push_str(token);
                self.recompute_preview();
                self.sync_cursor_end()
            }
            Message::InsertOperator(op) => {
                self.snapshot_for_undo();
                self.committed_result = false;
                if self.expression.trim().is_empty() && op.trim() != "-" && op.trim() != "−" {
                    if self.mode == CalcMode::Programmer {
                        self.expression.push('0');
                    } else {
                        self.expression.push_str("ans");
                    }
                }
                self.expression.push_str(op);
                self.recompute_preview();
                self.sync_cursor_end()
            }
            Message::InsertFunction(func) => {
                self.snapshot_for_undo();
                if self.committed_result {
                    let prev = self.expression.trim().to_string();
                    self.committed_result = false;
                    if !prev.is_empty() && func.ends_with('(') {
                        self.expression = format!("{func}{prev})");
                    } else {
                        self.expression = func.to_string();
                    }
                } else {
                    self.expression.push_str(func);
                }
                self.recompute_preview();
                self.sync_cursor_end()
            }
            Message::InsertPostfix(op) => {
                self.snapshot_for_undo();
                self.committed_result = false;
                self.expression.push_str(op);
                self.recompute_preview();
                self.sync_cursor_end()
            }
            Message::InsertParens => {
                self.insert_smart_parens();
                self.sync_cursor_end()
            }
            Message::InsertReciprocal => {
                self.snapshot_for_undo();
                let trimmed = self.expression.trim().to_string();
                if trimmed.is_empty() {
                    self.expression = "1 ÷ (".to_string();
                } else {
                    self.expression = format!("1 ÷ ({trimmed})");
                }
                self.committed_result = false;
                self.recompute_preview();
                self.sync_cursor_end()
            }
            Message::InsertAbs => {
                self.snapshot_for_undo();
                let trimmed = self.expression.trim().to_string();
                if trimmed.is_empty() {
                    self.expression = "abs(".to_string();
                } else if self.committed_result {
                    self.expression = format!("abs({trimmed})");
                } else {
                    self.expression.push_str("abs(");
                }
                self.committed_result = false;
                self.recompute_preview();
                self.sync_cursor_end()
            }
            Message::ToggleSign => {
                self.toggle_sign();
                self.sync_cursor_end()
            }
            Message::Backspace => {
                if !self.expression.is_empty() {
                    self.snapshot_for_undo();
                    self.committed_result = false;
                    // Trim trailing padded multi-word operators cleanly in one tap.
                    let trimmed = self.expression.trim_end();
                    let removed_word_op = [
                        " AND", " OR", " XOR", " NOT", " MOD", " mod", " <<", " >>", " +", " −",
                        " -", " ×", " ÷",
                    ]
                    .iter()
                    .find_map(|suffix| {
                        if self.expression.ends_with(&format!("{suffix} ")) {
                            Some(self.expression.len() - suffix.len() - 1)
                        } else if trimmed.ends_with(suffix)
                            && trimmed.len() == self.expression.len()
                        {
                            Some(self.expression.len() - suffix.len())
                        } else {
                            None
                        }
                    });
                    if self.expression == "NOT " || self.expression == "NOT" {
                        self.expression.clear();
                    } else if let Some(new_len) = removed_word_op {
                        self.expression.truncate(new_len);
                    } else {
                        self.expression.pop();
                    }
                    self.recompute_preview();
                }
                self.sync_cursor_end()
            }
            Message::ClearAll => {
                if !self.expression.is_empty() {
                    self.snapshot_for_undo();
                    self.expression.clear();
                }
                self.committed_result = false;
                self.preview = PreviewState::Empty;
                operation::focus(self.input_id.clone())
            }
            Message::Evaluate => self.evaluate_and_commit(),
            Message::Undo => {
                if let Some(prev) = self.undo_stack.pop() {
                    if self.redo_stack.len() >= MAX_UNDO {
                        self.redo_stack.remove(0);
                    }
                    self.redo_stack.push(self.expression.clone());
                    self.expression = prev;
                    self.committed_result = false;
                    self.recompute_preview();
                    return self.sync_cursor_end();
                }
                Task::none()
            }
            Message::Redo => {
                if let Some(next) = self.redo_stack.pop() {
                    if self.undo_stack.len() >= MAX_UNDO {
                        self.undo_stack.remove(0);
                    }
                    self.undo_stack.push(self.expression.clone());
                    self.expression = next;
                    self.committed_result = false;
                    self.recompute_preview();
                    return self.sync_cursor_end();
                }
                Task::none()
            }
            Message::SetMode(target) => self.switch_mode(target),
            Message::ToggleAngleUnit => {
                self.angle_unit = self.angle_unit.toggle();
                self.recompute_preview();
                self.persist_state();
                Task::none()
            }
            Message::ToggleSecondFn => {
                self.second_fn = !self.second_fn;
                Task::none()
            }
            Message::SetBase(next_base) => {
                if self.base == next_base {
                    return Task::none();
                }
                let prev_base = self.base;
                self.base = next_base;
                if self.committed_result {
                    if let PreviewState::Int { value } = self.preview {
                        self.expression =
                            prog::format_raw(value, next_base, self.word_size, self.signedness);
                    }
                } else if !self.expression.trim().is_empty() {
                    self.snapshot_for_undo();
                    self.expression = prog::rewrite_base(&self.expression, prev_base, next_base);
                }
                self.recompute_preview();
                self.persist_state();
                self.sync_cursor_end()
            }
            Message::CycleWordSize => {
                self.word_size = self.word_size.cycle();
                self.last_prog_ans = self.word_size.truncate(self.last_prog_ans);
                if self.committed_result
                    && let PreviewState::Int { value } = self.preview
                {
                    let masked = self.word_size.truncate(value);
                    self.expression =
                        prog::format_raw(masked, self.base, self.word_size, self.signedness);
                }
                self.recompute_preview();
                self.persist_state();
                Task::none()
            }
            Message::ToggleSignedness => {
                self.signedness = self.signedness.toggle();
                if self.committed_result
                    && self.base == NumBase::Dec
                    && let PreviewState::Int { value } = self.preview
                {
                    self.expression =
                        prog::format_raw(value, NumBase::Dec, self.word_size, self.signedness);
                }
                self.recompute_preview();
                self.persist_state();
                Task::none()
            }
            Message::ToggleHistory => {
                self.history_expanded = !self.history_expanded;
                self.persist_state();
                Task::none()
            }
            Message::ReuseHistoryExpr(idx) => {
                if let Some(entry) = self.history.get(idx).cloned() {
                    let mode_task = if entry.mode != self.mode {
                        self.switch_mode(entry.mode)
                    } else {
                        Task::none()
                    };
                    if let Some(base) = entry.prog_base {
                        self.base = base;
                        self.persist_state();
                    }
                    self.snapshot_for_undo();
                    self.expression = entry.expression;
                    self.committed_result = false;
                    self.recompute_preview();
                    return Task::batch([mode_task, self.sync_cursor_end()]);
                }
                Task::none()
            }
            Message::ReuseHistoryResult(idx) => {
                if let Some(entry) = self.history.get(idx).cloned() {
                    let mode_task = if (entry.mode == CalcMode::Programmer)
                        != (self.mode == CalcMode::Programmer)
                    {
                        self.switch_mode(entry.mode)
                    } else {
                        Task::none()
                    };
                    let insert_val = match (self.mode, entry.prog_base) {
                        (CalcMode::Programmer, Some(entry_base)) if entry_base != self.base => {
                            match entry_base {
                                NumBase::Hex => format!("0x{}", entry.raw_result),
                                NumBase::Oct => format!("0o{}", entry.raw_result),
                                NumBase::Bin => format!("0b{}", entry.raw_result),
                                NumBase::Dec => {
                                    prog::rewrite_base(&entry.raw_result, NumBase::Dec, self.base)
                                }
                            }
                        }
                        _ => entry.raw_result.clone(),
                    };
                    self.snapshot_for_undo();
                    if self.committed_result || self.expression.trim().is_empty() {
                        self.expression = insert_val;
                        self.committed_result = false;
                    } else {
                        self.expression.push_str(&insert_val);
                    }
                    self.recompute_preview();
                    let copy_task = self.copy_text(entry.raw_result, "Copied & inserted result");
                    return Task::batch([mode_task, copy_task, self.sync_cursor_end()]);
                }
                Task::none()
            }
            Message::ClearHistory => {
                self.history.clear();
                self.show_toast("History cleared", ToastKind::Info)
            }
            Message::CopyResult => {
                let raw = match &self.preview {
                    PreviewState::Float { raw, .. } => Some(raw.clone()),
                    PreviewState::Int { value } => Some(prog::format_raw(
                        *value,
                        self.base,
                        self.word_size,
                        self.signedness,
                    )),
                    _ => {
                        let trimmed = self.expression.trim();
                        (!trimmed.is_empty()).then(|| trimmed.to_string())
                    }
                };
                if let Some(value) = raw {
                    self.copy_text(value, "Copied result")
                } else {
                    self.show_toast("Nothing to copy", ToastKind::Info)
                }
            }
            Message::CopyBaseValue(base) => {
                let val = self.current_prog_value();
                let raw = prog::format_raw(val, base, self.word_size, self.signedness);
                self.copy_text(raw, &format!("Copied {} value", base.label()))
            }
            Message::DismissToast(id) => {
                if self.toast.as_ref().is_some_and(|t| t.id == id) {
                    self.toast = None;
                }
                Task::none()
            }
            Message::WindowOpened(id) => {
                self.window_id = Some(id);
                operation::focus(self.input_id.clone())
            }
            Message::WindowResized(w, h) => {
                if w.is_finite() && h.is_finite() && w > 0.0 && h > 0.0 {
                    self.window_size = (w, h);
                }
                Task::none()
            }
            Message::DragWindow => self.window_id.map(window::drag).unwrap_or_else(Task::none),
            Message::CloseRequested(id) => {
                self.persist_state();
                window::close(id)
            }
            Message::TickTheme => {
                if let Some((next_theme, next_stamp)) =
                    AppTheme::load_if_changed(self.theme_stamp.as_ref())
                {
                    self.theme = next_theme;
                    self.theme_stamp = Some(next_stamp);
                }
                Task::none()
            }
            Message::KeyPressed {
                key,
                modified_key,
                modifiers,
                text,
                captured,
            } => self.handle_key_press(key, modified_key, modifiers, text, captured),
            Message::IpcReceived(cmd) => match cmd {
                IpcCommand::Focus => {
                    crate::focus_hyprland_window();
                    operation::focus(self.input_id.clone())
                }
                IpcCommand::Toggle => {
                    self.persist_state();
                    self.window_id.map(window::close).unwrap_or_else(iced::exit)
                }
                IpcCommand::SetMode(mode) => self.switch_mode(mode),
                IpcCommand::SetExpression(expr) => {
                    self.snapshot_for_undo();
                    self.expression = expr;
                    self.committed_result = false;
                    self.recompute_preview();
                    self.sync_cursor_end()
                }
            },
        }
    }

    pub fn view(&self) -> Element<'_, Message> {
        view::render(self)
    }

    pub fn subscription(&self) -> Subscription<Message> {
        let theme_tick = Subscription::run(theme_tick_stream);
        let ipc_stream = Subscription::run(ipc_command_stream);
        let events = event::listen_with(map_runtime_event);
        Subscription::batch([theme_tick, ipc_stream, events])
    }
}

fn theme_tick_stream() -> impl iced_futures::futures::Stream<Item = Message> {
    stream::unfold((), |_| async {
        futures_timer::Delay::new(Duration::from_secs(2)).await;
        Some((Message::TickTheme, ()))
    })
}

fn ipc_command_stream() -> impl iced_futures::futures::Stream<Item = Message> {
    use iced_futures::futures::StreamExt;
    stream::unfold(crate::take_ipc_receiver(), |maybe_rx| async move {
        let mut rx = maybe_rx?;
        let cmd = rx.next().await?;
        Some((Message::IpcReceived(cmd), Some(rx)))
    })
}

fn map_runtime_event(ev: Event, status: event::Status, window_id: window::Id) -> Option<Message> {
    match ev {
        Event::Window(window::Event::Opened { .. }) => Some(Message::WindowOpened(window_id)),
        Event::Window(window::Event::Resized(size)) => {
            Some(Message::WindowResized(size.width, size.height))
        }
        Event::Window(window::Event::CloseRequested) => Some(Message::CloseRequested(window_id)),
        Event::Keyboard(keyboard::Event::KeyPressed {
            key,
            modified_key,
            modifiers,
            text,
            ..
        }) => Some(Message::KeyPressed {
            key,
            modified_key,
            modifiers,
            text: text.map(|s| s.to_string()),
            captured: status == event::Status::Captured,
        }),
        _ => None,
    }
}
