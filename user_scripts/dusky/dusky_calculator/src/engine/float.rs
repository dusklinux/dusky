//! Pure-Rust floating-point expression tokenizer, Pratt parser, evaluator, and
//! 14-significant-digit formatter for Basic and Scientific modes.

use super::{AngleUnit, CalcError};

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
enum ConstKind {
    Pi,
    E,
    Ans,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
enum FuncKind {
    Sin,
    Cos,
    Tan,
    Asin,
    Acos,
    Atan,
    Sinh,
    Cosh,
    Tanh,
    Asinh,
    Acosh,
    Atanh,
    Log10,
    Ln,
    Log2,
    Sqrt,
    Cbrt,
    Abs,
    Exp,
    Floor,
    Ceil,
    Round,
}

#[derive(Debug, Clone, Copy, PartialEq)]
enum Token {
    Number(f64),
    Const(ConstKind),
    Func(FuncKind),
    Plus,
    Minus,
    Mul,
    Div,
    Mod,
    Pow,
    Percent,
    Bang,
    Sq,
    Cube,
    LParen,
    RParen,
}

impl Token {
    fn ends_value(self) -> bool {
        matches!(
            self,
            Self::Number(_)
                | Self::Const(_)
                | Self::RParen
                | Self::Percent
                | Self::Bang
                | Self::Sq
                | Self::Cube
        )
    }

    fn starts_value(self) -> bool {
        matches!(
            self,
            Self::Number(_) | Self::Const(_) | Self::Func(_) | Self::LParen
        )
    }
}

fn tokenize(input: &str) -> Result<Vec<Token>, CalcError> {
    let chars: Vec<char> = input.chars().collect();
    let len = chars.len();
    let mut i = 0usize;
    let mut raw_tokens = Vec::with_capacity(len / 2 + 4);

    while i < len {
        let ch = chars[i];
        if ch.is_whitespace() {
            i += 1;
            continue;
        }

        // Numeric literal: digits or leading '.' followed by a digit.
        if ch.is_ascii_digit() || (ch == '.' && i + 1 < len && chars[i + 1].is_ascii_digit()) {
            let mut buf = String::new();
            let mut seen_dot = false;

            while i < len {
                let c = chars[i];
                if c.is_ascii_digit() {
                    buf.push(c);
                    i += 1;
                } else if c == '.' && !seen_dot {
                    seen_dot = true;
                    buf.push(c);
                    i += 1;
                } else if (c == ',' || c == '_')
                    && !seen_dot
                    && i + 1 < len
                    && chars[i + 1].is_ascii_digit()
                {
                    // Allow pasted thousands separators like 1,234.56.
                    i += 1;
                } else {
                    break;
                }
            }

            // Consume scientific notation exponent ONLY when followed by optional +/- and >=1 digit.
            // This keeps `2e` as `2 * e` while parsing `1e-5`, `2e3`, and `2e+3` cleanly.
            if i < len && matches!(chars[i], 'e' | 'E') {
                let mut look = i + 1;
                let mut sign: Option<char> = None;
                if look < len && matches!(chars[look], '+' | '-' | '−') {
                    sign = Some(if chars[look] == '+' { '+' } else { '-' });
                    look += 1;
                }
                if look < len && chars[look].is_ascii_digit() {
                    buf.push('e');
                    if let Some(s) = sign {
                        buf.push(s);
                    }
                    i = look;
                    while i < len && chars[i].is_ascii_digit() {
                        buf.push(chars[i]);
                        i += 1;
                    }
                }
            }

            let value: f64 = buf
                .parse()
                .map_err(|_| CalcError::Syntax(format!("Invalid number '{buf}'")))?;
            if !value.is_finite() {
                return Err(CalcError::Overflow(
                    "Number exceeds floating-point range".into(),
                ));
            }
            raw_tokens.push(Token::Number(value));
            continue;
        }

        // Identifiers: constants, functions, and `mod`.
        if ch.is_ascii_alphabetic() {
            let start = i;
            while i < len && chars[i].is_ascii_alphabetic() {
                i += 1;
            }
            let word: String = chars[start..i].iter().collect();
            let lower = word.to_ascii_lowercase();

            // Support `log2` and `log10` without absorbing trailing digits on constants like `e2` or `pi2`.
            if lower == "log" && i < len {
                if chars[i] == '2' && (i + 1 == len || !chars[i + 1].is_ascii_digit()) {
                    i += 1;
                    raw_tokens.push(Token::Func(FuncKind::Log2));
                    continue;
                }
                if i + 1 < len
                    && chars[i] == '1'
                    && chars[i + 1] == '0'
                    && (i + 2 == len || !chars[i + 2].is_ascii_digit())
                {
                    i += 2;
                    raw_tokens.push(Token::Func(FuncKind::Log10));
                    continue;
                }
            }

            let token = match lower.as_str() {
                "pi" => Token::Const(ConstKind::Pi),
                "e" => Token::Const(ConstKind::E),
                "ans" => Token::Const(ConstKind::Ans),
                "mod" => Token::Mod,
                "sin" => Token::Func(FuncKind::Sin),
                "cos" => Token::Func(FuncKind::Cos),
                "tan" => Token::Func(FuncKind::Tan),
                "asin" | "arcsin" => Token::Func(FuncKind::Asin),
                "acos" | "arccos" => Token::Func(FuncKind::Acos),
                "atan" | "arctan" => Token::Func(FuncKind::Atan),
                "sinh" => Token::Func(FuncKind::Sinh),
                "cosh" => Token::Func(FuncKind::Cosh),
                "tanh" => Token::Func(FuncKind::Tanh),
                "asinh" | "arsinh" => Token::Func(FuncKind::Asinh),
                "acosh" | "arcosh" => Token::Func(FuncKind::Acosh),
                "atanh" | "artanh" => Token::Func(FuncKind::Atanh),
                "log" => Token::Func(FuncKind::Log10),
                "ln" => Token::Func(FuncKind::Ln),
                "sqrt" => Token::Func(FuncKind::Sqrt),
                "cbrt" => Token::Func(FuncKind::Cbrt),
                "abs" => Token::Func(FuncKind::Abs),
                "exp" => Token::Func(FuncKind::Exp),
                "floor" => Token::Func(FuncKind::Floor),
                "ceil" => Token::Func(FuncKind::Ceil),
                "round" => Token::Func(FuncKind::Round),
                _ => {
                    return Err(CalcError::Syntax(format!("Unknown identifier '{word}'")));
                }
            };
            raw_tokens.push(token);
            continue;
        }

        // Single- and multi-character operators / Unicode math glyphs.
        match ch {
            '+' => {
                raw_tokens.push(Token::Plus);
                i += 1;
            }
            '-' | '−' => {
                raw_tokens.push(Token::Minus);
                i += 1;
            }
            '*' => {
                if i + 1 < len && chars[i + 1] == '*' {
                    raw_tokens.push(Token::Pow);
                    i += 2;
                } else {
                    raw_tokens.push(Token::Mul);
                    i += 1;
                }
            }
            '×' | '·' => {
                raw_tokens.push(Token::Mul);
                i += 1;
            }
            '/' | '÷' => {
                raw_tokens.push(Token::Div);
                i += 1;
            }
            '^' => {
                raw_tokens.push(Token::Pow);
                i += 1;
            }
            '%' => {
                raw_tokens.push(Token::Percent);
                i += 1;
            }
            '!' => {
                raw_tokens.push(Token::Bang);
                i += 1;
            }
            '(' => {
                raw_tokens.push(Token::LParen);
                i += 1;
            }
            ')' => {
                raw_tokens.push(Token::RParen);
                i += 1;
            }
            'π' => {
                raw_tokens.push(Token::Const(ConstKind::Pi));
                i += 1;
            }
            '√' => {
                raw_tokens.push(Token::Func(FuncKind::Sqrt));
                i += 1;
            }
            '∛' => {
                raw_tokens.push(Token::Func(FuncKind::Cbrt));
                i += 1;
            }
            '²' => {
                raw_tokens.push(Token::Sq);
                i += 1;
            }
            '³' => {
                raw_tokens.push(Token::Cube);
                i += 1;
            }
            _ => {
                return Err(CalcError::Syntax(format!("Unexpected character '{ch}'")));
            }
        }
    }

    // Implicit multiplication pass: insert `Mul` between value-ending and value-starting tokens,
    // except between two adjacent bare numbers (`2 3` stays a syntax error).
    let mut tokens = Vec::with_capacity(raw_tokens.len() + 4);
    for token in raw_tokens {
        if let Some(&prev) = tokens.last() {
            let both_numbers =
                matches!(prev, Token::Number(_)) && matches!(token, Token::Number(_));
            if !both_numbers && prev.ends_value() && token.starts_value() {
                tokens.push(Token::Mul);
            }
        }
        tokens.push(token);
    }

    Ok(tokens)
}

const ADD_L_BP: u8 = 10;
const ADD_R_BP: u8 = 11;
const MUL_L_BP: u8 = 20;
const MUL_R_BP: u8 = 21;
const UNARY_R_BP: u8 = 30;
const POW_L_BP: u8 = 41;
const POW_R_BP: u8 = 40;
const POSTFIX_L_BP: u8 = 50;

struct Parser<'a> {
    tokens: &'a [Token],
    pos: usize,
    angle_unit: AngleUnit,
    last_ans: f64,
}

impl<'a> Parser<'a> {
    fn peek(&self) -> Option<Token> {
        self.tokens.get(self.pos).copied()
    }

    fn next(&mut self) -> Option<Token> {
        let tok = self.peek()?;
        self.pos += 1;
        Some(tok)
    }

    fn parse_expr(&mut self, min_bp: u8) -> Result<f64, CalcError> {
        let first = self
            .next()
            .ok_or_else(|| CalcError::Syntax("Expected a value".into()))?;

        let mut lhs = match first {
            Token::Number(n) => n,
            Token::Const(ConstKind::Pi) => std::f64::consts::PI,
            Token::Const(ConstKind::E) => std::f64::consts::E,
            Token::Const(ConstKind::Ans) => self.last_ans,
            Token::Plus => self.parse_expr(UNARY_R_BP)?,
            Token::Minus => {
                let rhs = self.parse_expr(UNARY_R_BP)?;
                ensure_finite(-rhs)?
            }
            Token::LParen => {
                let inner = self.parse_expr(0)?;
                match self.next() {
                    Some(Token::RParen) => inner,
                    _ => return Err(CalcError::Syntax("Unclosed parenthesis".into())),
                }
            }
            Token::Func(func) => {
                let arg = if self.peek() == Some(Token::LParen) {
                    self.next();
                    let inner = self.parse_expr(0)?;
                    match self.next() {
                        Some(Token::RParen) => inner,
                        _ => return Err(CalcError::Syntax("Unclosed parenthesis".into())),
                    }
                } else {
                    self.parse_expr(UNARY_R_BP)?
                };
                apply_func(func, arg, self.angle_unit)?
            }
            Token::RParen => return Err(CalcError::Syntax("Unexpected ')'".into())),
            _ => return Err(CalcError::Syntax("Unexpected operator".into())),
        };

        loop {
            let Some(op) = self.peek() else {
                break;
            };

            // Postfix operators bind tighter than exponentiation and unary negation.
            match op {
                Token::Percent => {
                    if POSTFIX_L_BP < min_bp {
                        break;
                    }
                    self.next();
                    lhs = ensure_finite(lhs / 100.0)?;
                    continue;
                }
                Token::Bang => {
                    if POSTFIX_L_BP < min_bp {
                        break;
                    }
                    self.next();
                    lhs = factorial(lhs)?;
                    continue;
                }
                Token::Sq => {
                    if POSTFIX_L_BP < min_bp {
                        break;
                    }
                    self.next();
                    lhs = ensure_finite(lhs * lhs)?;
                    continue;
                }
                Token::Cube => {
                    if POSTFIX_L_BP < min_bp {
                        break;
                    }
                    self.next();
                    lhs = ensure_finite(lhs * lhs * lhs)?;
                    continue;
                }
                _ => {}
            }

            let Some((l_bp, r_bp)) = infix_binding_power(op) else {
                break;
            };
            if l_bp < min_bp {
                break;
            }

            self.next();
            let rhs = self.parse_expr(r_bp)?;
            lhs = match op {
                Token::Plus => ensure_finite(lhs + rhs)?,
                Token::Minus => ensure_finite(lhs - rhs)?,
                Token::Mul => ensure_finite(lhs * rhs)?,
                Token::Div => {
                    if rhs == 0.0 {
                        return Err(CalcError::DivisionByZero);
                    }
                    ensure_finite(lhs / rhs)?
                }
                Token::Mod => {
                    if rhs == 0.0 {
                        return Err(CalcError::DivisionByZero);
                    }
                    ensure_finite(lhs % rhs)?
                }
                Token::Pow => {
                    if lhs < 0.0 && rhs.fract() != 0.0 {
                        return Err(CalcError::Domain(
                            "Fractional power of negative number".into(),
                        ));
                    }
                    ensure_finite(lhs.powf(rhs))?
                }
                _ => unreachable!(),
            };
        }

        Ok(lhs)
    }
}

fn infix_binding_power(token: Token) -> Option<(u8, u8)> {
    match token {
        Token::Plus | Token::Minus => Some((ADD_L_BP, ADD_R_BP)),
        Token::Mul | Token::Div | Token::Mod => Some((MUL_L_BP, MUL_R_BP)),
        Token::Pow => Some((POW_L_BP, POW_R_BP)),
        _ => None,
    }
}

fn ensure_finite(val: f64) -> Result<f64, CalcError> {
    if val.is_nan() {
        Err(CalcError::Domain("Undefined result".into()))
    } else if val.is_infinite() {
        Err(CalcError::Overflow("Result overflow".into()))
    } else if val == 0.0 {
        Ok(0.0)
    } else {
        Ok(val)
    }
}

fn snap_zero(val: f64) -> f64 {
    if val.abs() < 1e-12 { 0.0 } else { val }
}

fn is_near_multiple_of_180(deg: f64) -> bool {
    let r = deg.rem_euclid(180.0);
    r < 1e-12 || (180.0 - r).abs() < 1e-12
}

fn apply_func(func: FuncKind, x: f64, unit: AngleUnit) -> Result<f64, CalcError> {
    let val = match func {
        FuncKind::Sin => match unit {
            AngleUnit::Deg => {
                if is_near_multiple_of_180(x) {
                    0.0
                } else {
                    snap_zero(x.to_radians().sin())
                }
            }
            AngleUnit::Rad => x.sin(),
        },
        FuncKind::Cos => match unit {
            AngleUnit::Deg => {
                if is_near_multiple_of_180(x - 90.0) {
                    0.0
                } else {
                    snap_zero(x.to_radians().cos())
                }
            }
            AngleUnit::Rad => x.cos(),
        },
        FuncKind::Tan => match unit {
            AngleUnit::Deg => {
                if is_near_multiple_of_180(x - 90.0) {
                    return Err(CalcError::Domain("tan is undefined at 90° + 180°k".into()));
                }
                if is_near_multiple_of_180(x) {
                    0.0
                } else {
                    x.to_radians().tan()
                }
            }
            AngleUnit::Rad => {
                if x.cos().abs() < 1e-15 {
                    return Err(CalcError::Domain("tan is undefined at π/2 + πk".into()));
                }
                x.tan()
            }
        },
        FuncKind::Asin => {
            if !(-1.0..=1.0).contains(&x) {
                return Err(CalcError::Domain("asin requires input in [-1, 1]".into()));
            }
            let r = x.asin();
            match unit {
                AngleUnit::Deg => r.to_degrees(),
                AngleUnit::Rad => r,
            }
        }
        FuncKind::Acos => {
            if !(-1.0..=1.0).contains(&x) {
                return Err(CalcError::Domain("acos requires input in [-1, 1]".into()));
            }
            let r = x.acos();
            match unit {
                AngleUnit::Deg => r.to_degrees(),
                AngleUnit::Rad => r,
            }
        }
        FuncKind::Atan => {
            let r = x.atan();
            match unit {
                AngleUnit::Deg => r.to_degrees(),
                AngleUnit::Rad => r,
            }
        }
        FuncKind::Sinh => x.sinh(),
        FuncKind::Cosh => x.cosh(),
        FuncKind::Tanh => x.tanh(),
        FuncKind::Asinh => x.asinh(),
        FuncKind::Acosh => {
            if x < 1.0 {
                return Err(CalcError::Domain("acosh requires input ≥ 1".into()));
            }
            x.acosh()
        }
        FuncKind::Atanh => {
            if x <= -1.0 || x >= 1.0 {
                return Err(CalcError::Domain("atanh requires input in (-1, 1)".into()));
            }
            x.atanh()
        }
        FuncKind::Log10 => {
            if x <= 0.0 {
                return Err(CalcError::Domain("log requires positive input".into()));
            }
            x.log10()
        }
        FuncKind::Ln => {
            if x <= 0.0 {
                return Err(CalcError::Domain("ln requires positive input".into()));
            }
            x.ln()
        }
        FuncKind::Log2 => {
            if x <= 0.0 {
                return Err(CalcError::Domain("log2 requires positive input".into()));
            }
            x.log2()
        }
        FuncKind::Sqrt => {
            if x < 0.0 {
                return Err(CalcError::Domain("Square root of negative number".into()));
            }
            x.sqrt()
        }
        FuncKind::Cbrt => x.cbrt(),
        FuncKind::Abs => x.abs(),
        FuncKind::Exp => x.exp(),
        FuncKind::Floor => x.floor(),
        FuncKind::Ceil => x.ceil(),
        FuncKind::Round => x.round(),
    };
    ensure_finite(val)
}

fn factorial(x: f64) -> Result<f64, CalcError> {
    if !x.is_finite() || x < 0.0 {
        return Err(CalcError::Domain(
            "Factorial requires a non-negative integer".into(),
        ));
    }
    let rounded = x.round();
    if (x - rounded).abs() > 1e-12 {
        return Err(CalcError::Domain("Factorial requires an integer".into()));
    }
    if rounded > 170.0 {
        return Err(CalcError::Overflow("Factorial overflow (max 170!)".into()));
    }
    let n = rounded as u32;
    let mut acc = 1.0_f64;
    for k in 2..=n {
        acc *= k as f64;
    }
    ensure_finite(acc)
}

/// Strict evaluation used when the user commits with `=` or `Enter`.
pub fn evaluate(expr: &str, angle_unit: AngleUnit, last_ans: f64) -> Result<f64, CalcError> {
    if expr.trim().is_empty() {
        return Err(CalcError::Empty);
    }
    let tokens = tokenize(expr)?;
    if tokens.is_empty() {
        return Err(CalcError::Empty);
    }

    let mut parser = Parser {
        tokens: &tokens,
        pos: 0,
        angle_unit,
        last_ans,
    };
    let value = parser.parse_expr(0)?;
    if parser.pos != tokens.len() {
        return Err(CalcError::Syntax("Unexpected trailing tokens".into()));
    }
    ensure_finite(value)
}

/// Forgiving live preview evaluation: auto-balances unclosed `(` groups and
/// suppresses incomplete-expression noise while the user is typing.
pub fn evaluate_preview(expr: &str, angle_unit: AngleUnit, last_ans: f64) -> Option<f64> {
    let trimmed = expr.trim();
    if trimmed.is_empty() {
        return None;
    }
    if let Ok(val) = evaluate(trimmed, angle_unit, last_ans) {
        return Some(val);
    }

    let mut open = 0usize;
    let mut close = 0usize;
    for ch in trimmed.chars() {
        match ch {
            '(' => open += 1,
            ')' => close += 1,
            _ => {}
        }
    }
    if open > close {
        let mut balanced = String::with_capacity(trimmed.len() + (open - close));
        balanced.push_str(trimmed);
        for _ in 0..(open - close) {
            balanced.push(')');
        }
        return evaluate(&balanced, angle_unit, last_ans).ok();
    }

    None
}

/// Format an `f64` cleanly to 14 significant digits without thousands separators,
/// eliminating binary float noise (e.g. `0.1 + 0.2 -> "0.3"`) while preserving
/// exact integers up to `10^14 - 1`.
pub fn format_raw(value: f64) -> String {
    if !value.is_finite() {
        return "Error".to_string();
    }
    if value == 0.0 {
        return "0".to_string();
    }

    let negative = value.is_sign_negative();
    let sci = format!("{:.13e}", value.abs());
    let Some((mantissa, exp_str)) = sci.split_once('e') else {
        return value.to_string();
    };
    let Ok(exp) = exp_str.parse::<i32>() else {
        return value.to_string();
    };

    let digits: String = mantissa.chars().filter(|&c| c != '.').collect();
    let sig = digits.trim_end_matches('0');
    if sig.is_empty() {
        return "0".to_string();
    }

    let body = if (-6..14).contains(&exp) {
        if exp >= 0 {
            let int_digits = (exp as usize) + 1;
            if sig.len() <= int_digits {
                let mut out = String::with_capacity(int_digits);
                out.push_str(sig);
                for _ in 0..(int_digits - sig.len()) {
                    out.push('0');
                }
                out
            } else {
                let mut out = String::with_capacity(sig.len() + 1);
                out.push_str(&sig[..int_digits]);
                out.push('.');
                out.push_str(&sig[int_digits..]);
                out
            }
        } else {
            let leading_zeros = (-exp - 1) as usize;
            let mut out = String::with_capacity(2 + leading_zeros + sig.len());
            out.push_str("0.");
            for _ in 0..leading_zeros {
                out.push('0');
            }
            out.push_str(sig);
            out
        }
    } else if sig.len() == 1 {
        format!("{sig}e{exp:+}")
    } else {
        format!("{}.{}e{exp:+}", &sig[..1], &sig[1..])
    };

    if negative && body != "0" {
        format!("-{body}")
    } else {
        body
    }
}

/// Format an `f64` for display with comma grouping on plain decimal integer parts.
pub fn format_display(value: f64) -> String {
    let raw = format_raw(value);
    if raw.contains('e') || raw.contains('E') || raw == "Error" {
        return raw;
    }

    let (sign, rest) = match raw.strip_prefix('-') {
        Some(stripped) => ("-", stripped),
        None => ("", raw.as_str()),
    };
    let (int_part, frac_part) = match rest.split_once('.') {
        Some((int_p, frac_p)) => (int_p, Some(frac_p)),
        None => (rest, None),
    };

    let grouped_int = group_decimal_digits(int_part);
    match frac_part {
        Some(frac) => format!("{sign}{grouped_int}.{frac}"),
        None => format!("{sign}{grouped_int}"),
    }
}

pub(crate) fn group_decimal_digits(digits: &str) -> String {
    if digits.len() <= 3 {
        return digits.to_string();
    }
    let mut out = String::with_capacity(digits.len() + digits.len() / 3);
    let first_group = digits.len() % 3;
    let mut idx = 0;
    if first_group > 0 {
        out.push_str(&digits[..first_group]);
        idx = first_group;
    }
    while idx < digits.len() {
        if !out.is_empty() {
            out.push(',');
        }
        out.push_str(&digits[idx..idx + 3]);
        idx += 3;
    }
    out
}

#[cfg(test)]
mod tests {
    use super::*;

    fn eval_deg(expr: &str) -> Result<f64, CalcError> {
        evaluate(expr, AngleUnit::Deg, 0.0)
    }

    fn eval_rad(expr: &str) -> Result<f64, CalcError> {
        evaluate(expr, AngleUnit::Rad, 0.0)
    }

    #[test]
    fn precedence_exponentiation_and_unary_minus_follow_math_convention() {
        assert_eq!(eval_deg("-2^2").unwrap(), -4.0);
        assert_eq!(eval_deg("(-2)^2").unwrap(), 4.0);
        assert_eq!(eval_deg("2^-3").unwrap(), 0.125);
        assert_eq!(eval_deg("2^3^2").unwrap(), 512.0);
        assert_eq!(eval_deg("2**3").unwrap(), 8.0);
        assert_eq!(eval_deg("2 + 3 × 4").unwrap(), 14.0);
        assert_eq!(eval_deg("(2 + 3) × 4").unwrap(), 20.0);
    }

    #[test]
    fn euler_constant_and_scientific_literals_disambiguate_cleanly() {
        let two_e = eval_deg("2e").unwrap();
        assert!((two_e - 2.0 * std::f64::consts::E).abs() < 1e-12);
        assert_eq!(eval_deg("1e-5").unwrap(), 1e-5);
        assert_eq!(eval_deg("2e3").unwrap(), 2000.0);
        assert_eq!(eval_deg("2e+3").unwrap(), 2000.0);
        assert_eq!(eval_deg("1.5E-2").unwrap(), 0.015);
    }

    #[test]
    fn implicit_multiplication_and_postfix_percent_and_factorial() {
        assert!((eval_deg("2π").unwrap() - 2.0 * std::f64::consts::PI).abs() < 1e-12);
        assert_eq!(eval_deg("2(3+4)").unwrap(), 14.0);
        assert_eq!(eval_deg("(2)(3)").unwrap(), 6.0);
        assert_eq!(eval_deg("(2+3)4").unwrap(), 20.0);
        assert!((eval_deg("2sin(30)").unwrap() - 1.0).abs() < 1e-12);
        assert_eq!(eval_deg("2√9").unwrap(), 6.0);
        assert_eq!(eval_deg("50%").unwrap(), 0.5);
        assert_eq!(eval_deg("200 × 50%").unwrap(), 100.0);
        assert_eq!(eval_deg("0!").unwrap(), 1.0);
        assert_eq!(eval_deg("5!").unwrap(), 120.0);
        assert_eq!(eval_deg("-3!").unwrap(), -6.0);
        assert_eq!(eval_deg("4²").unwrap(), 16.0);
        assert!(matches!(eval_deg("2 3"), Err(CalcError::Syntax(_))));
        assert!(matches!(eval_deg("(-1)!"), Err(CalcError::Domain(_))));
        assert!(matches!(eval_deg("2.5!"), Err(CalcError::Domain(_))));
        assert!(matches!(eval_deg("171!"), Err(CalcError::Overflow(_))));
    }

    #[test]
    fn trig_degrees_radians_and_domain_errors() {
        assert_eq!(format_raw(eval_deg("sin(30)").unwrap()), "0.5");
        assert_eq!(eval_deg("sin(180)").unwrap(), 0.0);
        assert_eq!(eval_deg("cos(90)").unwrap(), 0.0);
        assert_eq!(eval_deg("tan(0)").unwrap(), 0.0);
        assert!(matches!(eval_deg("tan(90)"), Err(CalcError::Domain(_))));
        assert!(matches!(eval_deg("tan(270)"), Err(CalcError::Domain(_))));
        assert!(matches!(eval_deg("tan(-90)"), Err(CalcError::Domain(_))));
        assert_eq!(format_raw(eval_rad("sin(π/2)").unwrap()), "1");
        assert_eq!(format_raw(eval_deg("asin(0.5)").unwrap()), "30");
        assert!(matches!(eval_deg("asin(1.1)"), Err(CalcError::Domain(_))));
        assert!(matches!(eval_deg("ln(0)"), Err(CalcError::Domain(_))));
        assert!(matches!(eval_deg("sqrt(-1)"), Err(CalcError::Domain(_))));
        assert!(matches!(eval_deg("1 ÷ 0"), Err(CalcError::DivisionByZero)));
    }

    #[test]
    fn parentheseless_functions_and_auto_balanced_preview() {
        assert_eq!(format_raw(eval_deg("sin 30").unwrap()), "0.5");
        assert_eq!(eval_deg("sqrt 9").unwrap(), 3.0);
        assert_eq!(eval_deg("sqrt 9 * 2").unwrap(), 6.0);
        assert_eq!(eval_deg("log2(8)").unwrap(), 3.0);
        assert_eq!(eval_deg("log10(1000)").unwrap(), 3.0);

        assert_eq!(
            format_raw(evaluate_preview("sin(30", AngleUnit::Deg, 0.0).unwrap()),
            "0.5"
        );
        assert_eq!(
            evaluate_preview("2*(3+4", AngleUnit::Deg, 0.0).unwrap(),
            14.0
        );
        assert!(evaluate_preview("12 + ", AngleUnit::Deg, 0.0).is_none());
        assert_eq!(evaluate("2ans + 1", AngleUnit::Deg, 5.0).unwrap(), 11.0);
    }

    #[test]
    fn fourteen_sig_fig_formatting_eliminates_noise_and_preserves_integers() {
        assert_eq!(format_raw(0.1 + 0.2), "0.3");
        assert_eq!(format_raw(-0.0), "0");
        assert_eq!(format_raw(1_000_000_000_001.0), "1000000000001");
        assert_eq!(format_display(1_000_000_000_001.0), "1,000,000,000,001");
        assert_eq!(format_raw(1.25e15), "1.25e+15");
        assert_eq!(format_raw(4.2e-9), "4.2e-9");
        assert_eq!(format_raw(1e-6), "0.000001");
        assert_eq!(format_display(-1234567.5), "-1,234,567.5");
    }
}
