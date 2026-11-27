//! Pure-Rust integer & bitwise expression engine for Programmer mode.
//!
//! Evaluates on 64-bit bit patterns masked to `WordSize` (8/16/32/64-bit) with
//! signed two's complement or unsigned semantics, C-like bitwise precedence,
//! safe wrapping division, bounded shifts, and base-switch literal rewriting.

use super::float::group_decimal_digits;
use super::{CalcError, NumBase, Signedness, WordSize};

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct ProgConfig {
    pub base: NumBase,
    pub word_size: WordSize,
    pub signedness: Signedness,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
enum Token {
    Number { value: u64, prefixed: bool },
    Ans,
    Plus,
    Minus,
    Mul,
    Div,
    Mod,
    And,
    Or,
    Xor,
    Not,
    Shl,
    Shr,
    UShr,
    LParen,
    RParen,
}

#[derive(Debug, Clone, Copy)]
struct SpannedToken {
    token: Token,
    start: usize,
    end: usize,
}

fn tokenize(input: &str, base: NumBase) -> Result<Vec<SpannedToken>, CalcError> {
    let bytes = input.as_bytes();
    let len = bytes.len();
    let mut i = 0usize;
    let mut tokens = Vec::with_capacity(len / 2 + 4);

    while i < len {
        let ch = input[i..].chars().next().unwrap();
        let ch_len = ch.len_utf8();

        if ch.is_whitespace() {
            i += ch_len;
            continue;
        }

        // Prefixed literals: 0x / 0b / 0o (accepted in any active base).
        if ch == '0' && i + 1 < len {
            let next = bytes[i + 1] as char;
            let prefix_radix = match next {
                'x' | 'X' => Some((16u32, "HEX")),
                'b' | 'B' => Some((2u32, "BIN")),
                'o' | 'O' => Some((8u32, "OCT")),
                _ => None,
            };
            if let Some((radix, label)) = prefix_radix {
                let start = i;
                i += 2;
                let digits_start = i;
                while i < len && (bytes[i].is_ascii_alphanumeric() || bytes[i] == b'_') {
                    i += 1;
                }
                let raw_digits = &input[digits_start..i];
                let clean: String = raw_digits.chars().filter(|&c| c != '_').collect();
                if clean.is_empty() {
                    return Err(CalcError::Syntax(format!(
                        "Expected {label} digits after prefix"
                    )));
                }
                for digit_ch in clean.chars() {
                    if digit_ch.to_digit(radix).is_none() {
                        return Err(CalcError::Syntax(format!(
                            "Invalid {label} digit '{digit_ch}'"
                        )));
                    }
                }
                let value = u64::from_str_radix(&clean, radix)
                    .map_err(|_| CalcError::Overflow("Integer exceeds 64-bit range".into()))?;
                tokens.push(SpannedToken {
                    token: Token::Number {
                        value,
                        prefixed: true,
                    },
                    start,
                    end: i,
                });
                continue;
            }
        }

        // Words (keywords or bare integer literals in the active base).
        if ch.is_ascii_alphanumeric() {
            let start = i;
            while i < len {
                let b = bytes[i];
                if b.is_ascii_alphanumeric()
                    || b == b'_'
                    || (base == NumBase::Dec
                        && b == b','
                        && i + 1 < len
                        && bytes[i + 1].is_ascii_digit())
                {
                    i += 1;
                } else {
                    break;
                }
            }
            let word = &input[start..i];
            let upper = word.to_ascii_uppercase();

            let token = match upper.as_str() {
                "AND" => Token::And,
                "OR" => Token::Or,
                "XOR" => Token::Xor,
                "NOT" => Token::Not,
                "MOD" => Token::Mod,
                "ANS" => Token::Ans,
                _ => {
                    let clean: String = word
                        .chars()
                        .filter(|&c| c != '_' && !(base == NumBase::Dec && c == ','))
                        .collect();
                    if clean.is_empty() {
                        return Err(CalcError::Syntax(format!("Invalid number '{word}'")));
                    }
                    let radix = base.radix();
                    for digit_ch in clean.chars() {
                        if digit_ch.to_digit(radix).is_none() {
                            return Err(CalcError::Syntax(format!(
                                "Invalid {} digit '{digit_ch}'",
                                base.label()
                            )));
                        }
                    }
                    let value = u64::from_str_radix(&clean, radix)
                        .map_err(|_| CalcError::Overflow("Integer exceeds 64-bit range".into()))?;
                    Token::Number {
                        value,
                        prefixed: false,
                    }
                }
            };
            tokens.push(SpannedToken {
                token,
                start,
                end: i,
            });
            continue;
        }

        // Multi-character and single-character operators.
        let start = i;
        let token = match ch {
            '<' if i + 1 < len && bytes[i + 1] == b'<' => {
                i += 2;
                Token::Shl
            }
            '>' if i + 2 < len && bytes[i + 1] == b'>' && bytes[i + 2] == b'>' => {
                i += 3;
                Token::UShr
            }
            '>' if i + 1 < len && bytes[i + 1] == b'>' => {
                i += 2;
                Token::Shr
            }
            '≪' => {
                i += ch_len;
                Token::Shl
            }
            '≫' => {
                i += ch_len;
                Token::Shr
            }
            '⋙' => {
                i += ch_len;
                Token::UShr
            }
            '+' => {
                i += 1;
                Token::Plus
            }
            '-' | '−' => {
                i += ch_len;
                Token::Minus
            }
            '*' | '×' => {
                i += ch_len;
                Token::Mul
            }
            '/' | '÷' => {
                i += ch_len;
                Token::Div
            }
            '%' => {
                i += 1;
                Token::Mod
            }
            '&' | '∧' => {
                i += ch_len;
                Token::And
            }
            '|' | '∨' => {
                i += ch_len;
                Token::Or
            }
            '^' | '⊻' => {
                i += ch_len;
                Token::Xor
            }
            '~' | '¬' => {
                i += ch_len;
                Token::Not
            }
            '(' => {
                i += 1;
                Token::LParen
            }
            ')' => {
                i += 1;
                Token::RParen
            }
            _ => {
                return Err(CalcError::Syntax(format!("Unexpected character '{ch}'")));
            }
        };
        tokens.push(SpannedToken {
            token,
            start,
            end: i,
        });
    }

    Ok(tokens)
}

const OR_L_BP: u8 = 10;
const OR_R_BP: u8 = 11;
const XOR_L_BP: u8 = 20;
const XOR_R_BP: u8 = 21;
const AND_L_BP: u8 = 30;
const AND_R_BP: u8 = 31;
const SHIFT_L_BP: u8 = 40;
const SHIFT_R_BP: u8 = 41;
const ADD_L_BP: u8 = 50;
const ADD_R_BP: u8 = 51;
const MUL_L_BP: u8 = 60;
const MUL_R_BP: u8 = 61;
const UNARY_R_BP: u8 = 70;

struct Parser<'a> {
    tokens: &'a [SpannedToken],
    pos: usize,
    cfg: ProgConfig,
    last_ans: u64,
}

impl<'a> Parser<'a> {
    fn peek(&self) -> Option<Token> {
        self.tokens.get(self.pos).map(|t| t.token)
    }

    fn next(&mut self) -> Option<Token> {
        let tok = self.peek()?;
        self.pos += 1;
        Some(tok)
    }

    fn parse_expr(&mut self, min_bp: u8) -> Result<u64, CalcError> {
        let first = self
            .next()
            .ok_or_else(|| CalcError::Syntax("Expected an integer".into()))?;

        let mut lhs = match first {
            Token::Number { value, .. } => self.cfg.word_size.truncate(value),
            Token::Ans => self.cfg.word_size.truncate(self.last_ans),
            Token::Plus => self.parse_expr(UNARY_R_BP)?,
            Token::Minus => {
                let rhs = self.parse_expr(UNARY_R_BP)?;
                self.cfg.word_size.truncate(0u64.wrapping_sub(rhs))
            }
            Token::Not => {
                let rhs = self.parse_expr(UNARY_R_BP)?;
                self.cfg.word_size.truncate(!rhs)
            }
            Token::LParen => {
                let inner = self.parse_expr(0)?;
                match self.next() {
                    Some(Token::RParen) => inner,
                    _ => return Err(CalcError::Syntax("Unclosed parenthesis".into())),
                }
            }
            Token::RParen => return Err(CalcError::Syntax("Unexpected ')'".into())),
            _ => return Err(CalcError::Syntax("Unexpected operator".into())),
        };

        loop {
            let Some(op) = self.peek() else {
                break;
            };
            let Some((l_bp, r_bp)) = infix_binding_power(op) else {
                break;
            };
            if l_bp < min_bp {
                break;
            }
            self.next();
            let rhs = self.parse_expr(r_bp)?;
            lhs = apply_binary(op, lhs, rhs, self.cfg)?;
        }

        Ok(lhs)
    }
}

fn infix_binding_power(token: Token) -> Option<(u8, u8)> {
    match token {
        Token::Or => Some((OR_L_BP, OR_R_BP)),
        Token::Xor => Some((XOR_L_BP, XOR_R_BP)),
        Token::And => Some((AND_L_BP, AND_R_BP)),
        Token::Shl | Token::Shr | Token::UShr => Some((SHIFT_L_BP, SHIFT_R_BP)),
        Token::Plus | Token::Minus => Some((ADD_L_BP, ADD_R_BP)),
        Token::Mul | Token::Div | Token::Mod => Some((MUL_L_BP, MUL_R_BP)),
        _ => None,
    }
}

fn apply_binary(op: Token, lhs: u64, rhs: u64, cfg: ProgConfig) -> Result<u64, CalcError> {
    let ws = cfg.word_size;
    let out = match op {
        Token::Plus => ws.truncate(lhs.wrapping_add(rhs)),
        Token::Minus => ws.truncate(lhs.wrapping_sub(rhs)),
        Token::Mul => ws.truncate(lhs.wrapping_mul(rhs)),
        Token::Div => {
            if rhs == 0 {
                return Err(CalcError::DivisionByZero);
            }
            match cfg.signedness {
                Signedness::Signed => {
                    let a = ws.to_signed(lhs);
                    let b = ws.to_signed(rhs);
                    ws.from_signed(a.wrapping_div(b))
                }
                Signedness::Unsigned => ws.truncate(lhs / rhs),
            }
        }
        Token::Mod => {
            if rhs == 0 {
                return Err(CalcError::DivisionByZero);
            }
            match cfg.signedness {
                Signedness::Signed => {
                    let a = ws.to_signed(lhs);
                    let b = ws.to_signed(rhs);
                    ws.from_signed(a.wrapping_rem(b))
                }
                Signedness::Unsigned => ws.truncate(lhs % rhs),
            }
        }
        Token::And => ws.truncate(lhs & rhs),
        Token::Or => ws.truncate(lhs | rhs),
        Token::Xor => ws.truncate(lhs ^ rhs),
        Token::Shl => {
            if cfg.signedness == Signedness::Signed && ws.to_signed(rhs) < 0 {
                return Err(CalcError::Domain("Negative shift count".into()));
            }
            if rhs >= ws.bits() as u64 {
                0
            } else {
                ws.truncate(lhs << (rhs as u32))
            }
        }
        Token::UShr => {
            if cfg.signedness == Signedness::Signed && ws.to_signed(rhs) < 0 {
                return Err(CalcError::Domain("Negative shift count".into()));
            }
            if rhs >= ws.bits() as u64 {
                0
            } else {
                ws.truncate(lhs >> (rhs as u32))
            }
        }
        Token::Shr => match cfg.signedness {
            Signedness::Signed => {
                if ws.to_signed(rhs) < 0 {
                    return Err(CalcError::Domain("Negative shift count".into()));
                }
                let a = ws.to_signed(lhs);
                if rhs >= ws.bits() as u64 {
                    if a < 0 { ws.mask() } else { 0 }
                } else {
                    ws.from_signed(a >> (rhs as u32))
                }
            }
            Signedness::Unsigned => {
                if rhs >= ws.bits() as u64 {
                    0
                } else {
                    ws.truncate(lhs >> (rhs as u32))
                }
            }
        },
        _ => unreachable!(),
    };
    Ok(out)
}

/// Strict Programmer-mode evaluation.
pub fn evaluate(expr: &str, cfg: ProgConfig, last_ans: u64) -> Result<u64, CalcError> {
    if expr.trim().is_empty() {
        return Err(CalcError::Empty);
    }
    let tokens = tokenize(expr, cfg.base)?;
    if tokens.is_empty() {
        return Err(CalcError::Empty);
    }

    let mut parser = Parser {
        tokens: &tokens,
        pos: 0,
        cfg,
        last_ans,
    };
    let value = parser.parse_expr(0)?;
    if parser.pos != tokens.len() {
        return Err(CalcError::Syntax("Unexpected trailing tokens".into()));
    }
    Ok(cfg.word_size.truncate(value))
}

/// Forgiving live preview evaluation with auto-balanced trailing parentheses.
pub fn evaluate_preview(expr: &str, cfg: ProgConfig, last_ans: u64) -> Option<u64> {
    let trimmed = expr.trim();
    if trimmed.is_empty() {
        return None;
    }
    if let Ok(val) = evaluate(trimmed, cfg, last_ans) {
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
        return evaluate(&balanced, cfg, last_ans).ok();
    }

    None
}

/// Rewrite bare (unprefixed) integer literals when switching bases so `255 + 1`
/// in DEC becomes `FF + 1` in HEX while leaving explicit `0x...` literals intact.
pub fn rewrite_base(expr: &str, from: NumBase, to: NumBase) -> String {
    if from == to || expr.trim().is_empty() {
        return expr.to_string();
    }
    let Ok(tokens) = tokenize(expr, from) else {
        return expr.to_string();
    };

    let mut out = String::with_capacity(expr.len() + 8);
    let mut cursor = 0usize;
    for tok in tokens {
        if let Token::Number {
            value,
            prefixed: false,
        } = tok.token
        {
            out.push_str(&expr[cursor..tok.start]);
            out.push_str(&format_raw_unsigned(value, to));
            cursor = tok.end;
        }
    }
    out.push_str(&expr[cursor..]);
    out
}

fn format_raw_unsigned(value: u64, base: NumBase) -> String {
    match base {
        NumBase::Hex => format!("{value:X}"),
        NumBase::Dec => value.to_string(),
        NumBase::Oct => format!("{value:o}"),
        NumBase::Bin => format!("{value:b}"),
    }
}

/// Format an integer without grouping separators (for clipboard copy or input insertion).
pub fn format_raw(
    value: u64,
    base: NumBase,
    word_size: WordSize,
    signedness: Signedness,
) -> String {
    let masked = word_size.truncate(value);
    match base {
        NumBase::Hex => format!("{masked:X}"),
        NumBase::Oct => format!("{masked:o}"),
        NumBase::Bin => format!("{masked:b}"),
        NumBase::Dec => match signedness {
            Signedness::Signed => word_size.to_signed(masked).to_string(),
            Signedness::Unsigned => masked.to_string(),
        },
    }
}

/// Format an integer with human-readable base grouping for live display.
pub fn format_grouped(
    value: u64,
    base: NumBase,
    word_size: WordSize,
    signedness: Signedness,
) -> String {
    let masked = word_size.truncate(value);
    match base {
        NumBase::Hex => group_from_right(&format!("{masked:X}"), 4, ' '),
        NumBase::Oct => group_from_right(&format!("{masked:o}"), 3, ' '),
        NumBase::Bin => {
            let raw = format!("{masked:b}");
            let rem = raw.len() % 4;
            let pad = if rem == 0 { 0 } else { 4 - rem };
            let mut padded = String::with_capacity(raw.len() + pad);
            for _ in 0..pad {
                padded.push('0');
            }
            padded.push_str(&raw);
            group_from_right(&padded, 4, ' ')
        }
        NumBase::Dec => {
            let raw = match signedness {
                Signedness::Signed => word_size.to_signed(masked).to_string(),
                Signedness::Unsigned => masked.to_string(),
            };
            match raw.strip_prefix('-') {
                Some(rest) => format!("-{}", group_decimal_digits(rest)),
                None => group_decimal_digits(&raw),
            }
        }
    }
}

/// Convenience helper returning `(base, grouped_display, raw_copy)` for all four bases.
pub fn format_all_bases(
    value: u64,
    word_size: WordSize,
    signedness: Signedness,
) -> [(NumBase, String, String); 4] {
    [
        (
            NumBase::Hex,
            format_grouped(value, NumBase::Hex, word_size, signedness),
            format_raw(value, NumBase::Hex, word_size, signedness),
        ),
        (
            NumBase::Dec,
            format_grouped(value, NumBase::Dec, word_size, signedness),
            format_raw(value, NumBase::Dec, word_size, signedness),
        ),
        (
            NumBase::Oct,
            format_grouped(value, NumBase::Oct, word_size, signedness),
            format_raw(value, NumBase::Oct, word_size, signedness),
        ),
        (
            NumBase::Bin,
            format_grouped(value, NumBase::Bin, word_size, signedness),
            format_raw(value, NumBase::Bin, word_size, signedness),
        ),
    ]
}

fn group_from_right(digits: &str, group: usize, sep: char) -> String {
    if digits.len() <= group {
        return digits.to_string();
    }
    let mut out = String::with_capacity(digits.len() + digits.len() / group);
    let first = digits.len() % group;
    let mut idx = 0;
    if first > 0 {
        out.push_str(&digits[..first]);
        idx = first;
    }
    while idx < digits.len() {
        if !out.is_empty() {
            out.push(sep);
        }
        out.push_str(&digits[idx..idx + group]);
        idx += group;
    }
    out
}

#[cfg(test)]
mod tests {
    use super::*;

    fn cfg(base: NumBase, word_size: WordSize, signedness: Signedness) -> ProgConfig {
        ProgConfig {
            base,
            word_size,
            signedness,
        }
    }

    #[test]
    fn c_like_bitwise_precedence_and_keywords_match_symbols() {
        let dec64 = cfg(NumBase::Dec, WordSize::W64, Signedness::Signed);
        assert_eq!(evaluate("1 + 2 << 3", dec64, 0).unwrap(), 24);
        assert_eq!(evaluate("0xFF & 1 << 3", dec64, 0).unwrap(), 8);
        assert_eq!(evaluate("0xFF AND 1 << 3", dec64, 0).unwrap(), 8);
        assert_eq!(evaluate("~0 & 0xFF", dec64, 0).unwrap(), 0xFF);
        assert_eq!(evaluate("NOT 0 AND 0xFF", dec64, 0).unwrap(), 0xFF);
        assert_eq!(evaluate("0b1010 XOR 0b1100", dec64, 0).unwrap(), 0b0110);
        assert_eq!(evaluate("0b1010 ^ 0b1100", dec64, 0).unwrap(), 0b0110);
        assert_eq!(evaluate("0b1010 OR 0b0101", dec64, 0).unwrap(), 0b1111);
        assert_eq!(evaluate("17 MOD 5", dec64, 0).unwrap(), 2);
        assert_eq!(evaluate("17 % 5", dec64, 0).unwrap(), 2);
    }

    #[test]
    fn word_size_wrapping_and_signed_min_division_never_panic() {
        // 8-bit signed & unsigned wrapping.
        let s8 = cfg(NumBase::Dec, WordSize::W8, Signedness::Signed);
        let u8c = cfg(NumBase::Dec, WordSize::W8, Signedness::Unsigned);
        let wrapped = evaluate("127 + 1", s8, 0).unwrap();
        assert_eq!(wrapped, 0x80);
        assert_eq!(WordSize::W8.to_signed(wrapped), -128);
        assert_eq!(
            format_raw(wrapped, NumBase::Dec, WordSize::W8, Signedness::Signed),
            "-128"
        );
        assert_eq!(
            format_raw(wrapped, NumBase::Dec, WordSize::W8, Signedness::Unsigned),
            "128"
        );
        assert_eq!(evaluate("255 + 1", u8c, 0).unwrap(), 0);

        // 16-bit & 32-bit truncation.
        let u16c = cfg(NumBase::Hex, WordSize::W16, Signedness::Unsigned);
        assert_eq!(evaluate("FFFF + 1", u16c, 0).unwrap(), 0);
        let u32c = cfg(NumBase::Hex, WordSize::W32, Signedness::Unsigned);
        assert_eq!(evaluate("FFFFFFFF + 2", u32c, 0).unwrap(), 1);

        // i64::MIN / -1 and i64::MIN % -1 must wrap cleanly without panicking.
        let s64 = cfg(NumBase::Hex, WordSize::W64, Signedness::Signed);
        assert_eq!(
            evaluate("8000000000000000 / -1", s64, 0).unwrap(),
            0x8000_0000_0000_0000
        );
        assert_eq!(evaluate("8000000000000000 MOD -1", s64, 0).unwrap(), 0);
        assert_eq!(evaluate("-128 / -1", s8, 0).unwrap(), 0x80);
        assert!(matches!(
            evaluate("10 / 0", s64, 0),
            Err(CalcError::DivisionByZero)
        ));
    }

    #[test]
    fn shifts_respect_signedness_and_word_width_bounds() {
        let s8 = cfg(NumBase::Hex, WordSize::W8, Signedness::Signed);
        let u8c = cfg(NumBase::Hex, WordSize::W8, Signedness::Unsigned);

        // Arithmetic right shift sign-extends; logical right shift zero-fills.
        assert_eq!(evaluate("80 >> 1", s8, 0).unwrap(), 0xC0);
        assert_eq!(evaluate("80 >> 1", u8c, 0).unwrap(), 0x40);

        // Over-width shifts saturate cleanly without panicking.
        assert_eq!(evaluate("80 >> 8", s8, 0).unwrap(), 0xFF);
        assert_eq!(evaluate("40 >> 8", s8, 0).unwrap(), 0x00);
        assert_eq!(evaluate("80 >> 8", u8c, 0).unwrap(), 0x00);
        assert_eq!(evaluate("1 << 8", u8c, 0).unwrap(), 0x00);

        // Negative shift counts in signed mode yield Domain error.
        let s64 = cfg(NumBase::Dec, WordSize::W64, Signedness::Signed);
        assert!(matches!(
            evaluate("1 << -1", s64, 0),
            Err(CalcError::Domain(_))
        ));
        assert!(matches!(
            evaluate("8 >> -1", s64, 0),
            Err(CalcError::Domain(_))
        ));
    }

    #[test]
    fn base_validation_and_token_rewriting_preserve_values() {
        let bin = cfg(NumBase::Bin, WordSize::W64, Signedness::Unsigned);
        let oct = cfg(NumBase::Oct, WordSize::W64, Signedness::Unsigned);
        let dec = cfg(NumBase::Dec, WordSize::W64, Signedness::Unsigned);
        assert!(matches!(evaluate("102", bin, 0), Err(CalcError::Syntax(_))));
        assert!(matches!(evaluate("78", oct, 0), Err(CalcError::Syntax(_))));
        assert!(matches!(evaluate("1A", dec, 0), Err(CalcError::Syntax(_))));

        assert_eq!(
            rewrite_base("255 + 1", NumBase::Dec, NumBase::Hex),
            "FF + 1"
        );
        assert_eq!(
            rewrite_base("FF AND 0F", NumBase::Hex, NumBase::Dec),
            "255 AND 15"
        );
        assert_eq!(
            rewrite_base("0xFF + 10", NumBase::Dec, NumBase::Hex),
            "0xFF + A"
        );
        assert_eq!(rewrite_base("10", NumBase::Dec, NumBase::Bin), "1010");
    }

    #[test]
    fn grouped_multi_base_formatting_renders_cleanly() {
        assert_eq!(
            format_grouped(
                0xDEAD_BEEF,
                NumBase::Hex,
                WordSize::W32,
                Signedness::Unsigned
            ),
            "DEAD BEEF"
        );
        assert_eq!(
            format_grouped(0x05, NumBase::Bin, WordSize::W8, Signedness::Unsigned),
            "0101"
        );
        assert_eq!(
            format_grouped(0xFF, NumBase::Bin, WordSize::W8, Signedness::Unsigned),
            "1111 1111"
        );
        assert_eq!(
            format_grouped(0xFF, NumBase::Dec, WordSize::W8, Signedness::Signed),
            "-1"
        );
        assert_eq!(
            format_grouped(1_234_567, NumBase::Dec, WordSize::W64, Signedness::Signed),
            "1,234,567"
        );
        assert_eq!(
            format_grouped(0o123456, NumBase::Oct, WordSize::W32, Signedness::Unsigned),
            "123 456"
        );
    }
}
