//! Core calculation types, modes, and dispatch facade for Dusky Calculator.

pub mod float;
pub mod prog;

use serde::{Deserialize, Serialize};
use std::fmt;

#[derive(Debug, Clone, Copy, PartialEq, Eq, Hash, Serialize, Deserialize, Default)]
#[serde(rename_all = "snake_case")]
pub enum CalcMode {
    #[default]
    Basic,
    Advanced,
    Programmer,
}

impl CalcMode {
    pub const ALL: [Self; 3] = [Self::Basic, Self::Advanced, Self::Programmer];

    pub fn parse(raw: &str) -> Option<Self> {
        match raw.trim().to_ascii_lowercase().as_str() {
            "basic" | "std" | "standard" => Some(Self::Basic),
            "advanced" | "sci" | "scientific" => Some(Self::Advanced),
            "programmer" | "prog" | "programming" => Some(Self::Programmer),
            _ => None,
        }
    }

    pub fn as_str(self) -> &'static str {
        match self {
            Self::Basic => "basic",
            Self::Advanced => "advanced",
            Self::Programmer => "programmer",
        }
    }

    pub fn short_label(self) -> &'static str {
        match self {
            Self::Basic => "Basic",
            Self::Advanced => "Sci",
            Self::Programmer => "Prog",
        }
    }

    pub fn full_label(self) -> &'static str {
        match self {
            Self::Basic => "Basic",
            Self::Advanced => "Scientific",
            Self::Programmer => "Programmer",
        }
    }
}

#[derive(Debug, Clone, Copy, PartialEq, Eq, Hash, Serialize, Deserialize, Default)]
#[serde(rename_all = "snake_case")]
pub enum AngleUnit {
    #[default]
    Deg,
    Rad,
}

impl AngleUnit {
    pub fn toggle(self) -> Self {
        match self {
            Self::Deg => Self::Rad,
            Self::Rad => Self::Deg,
        }
    }

    pub fn label(self) -> &'static str {
        match self {
            Self::Deg => "DEG",
            Self::Rad => "RAD",
        }
    }
}

#[derive(Debug, Clone, Copy, PartialEq, Eq, Hash, Serialize, Deserialize, Default)]
#[serde(rename_all = "snake_case")]
pub enum NumBase {
    Hex,
    #[default]
    Dec,
    Oct,
    Bin,
}

impl NumBase {
    pub const ALL: [Self; 4] = [Self::Hex, Self::Dec, Self::Oct, Self::Bin];

    pub fn radix(self) -> u32 {
        match self {
            Self::Hex => 16,
            Self::Dec => 10,
            Self::Oct => 8,
            Self::Bin => 2,
        }
    }

    pub fn label(self) -> &'static str {
        match self {
            Self::Hex => "HEX",
            Self::Dec => "DEC",
            Self::Oct => "OCT",
            Self::Bin => "BIN",
        }
    }

    pub fn allows_digit(self, digit: u32) -> bool {
        digit < self.radix()
    }
}

#[derive(Debug, Clone, Copy, PartialEq, Eq, Hash, Serialize, Deserialize, Default)]
#[serde(rename_all = "snake_case")]
pub enum WordSize {
    #[default]
    W64,
    W32,
    W16,
    W8,
}

impl WordSize {
    pub fn bits(self) -> u32 {
        match self {
            Self::W64 => 64,
            Self::W32 => 32,
            Self::W16 => 16,
            Self::W8 => 8,
        }
    }

    pub fn mask(self) -> u64 {
        match self {
            Self::W64 => u64::MAX,
            Self::W32 => 0xFFFF_FFFF,
            Self::W16 => 0xFFFF,
            Self::W8 => 0xFF,
        }
    }

    pub fn label(self) -> &'static str {
        match self {
            Self::W64 => "64-bit",
            Self::W32 => "32-bit",
            Self::W16 => "16-bit",
            Self::W8 => "8-bit",
        }
    }

    pub fn cycle(self) -> Self {
        match self {
            Self::W64 => Self::W32,
            Self::W32 => Self::W16,
            Self::W16 => Self::W8,
            Self::W8 => Self::W64,
        }
    }

    pub fn truncate(self, value: u64) -> u64 {
        value & self.mask()
    }

    pub fn to_signed(self, value: u64) -> i64 {
        let masked = value & self.mask();
        match self {
            Self::W64 => masked as i64,
            Self::W32 => (masked as u32) as i32 as i64,
            Self::W16 => (masked as u16) as i16 as i64,
            Self::W8 => (masked as u8) as i8 as i64,
        }
    }

    pub fn from_signed(self, value: i64) -> u64 {
        (value as u64) & self.mask()
    }
}

#[derive(Debug, Clone, Copy, PartialEq, Eq, Hash, Serialize, Deserialize, Default)]
#[serde(rename_all = "snake_case")]
pub enum Signedness {
    #[default]
    Signed,
    Unsigned,
}

impl Signedness {
    pub fn toggle(self) -> Self {
        match self {
            Self::Signed => Self::Unsigned,
            Self::Unsigned => Self::Signed,
        }
    }

    pub fn label(self) -> &'static str {
        match self {
            Self::Signed => "SGN",
            Self::Unsigned => "UNS",
        }
    }

    pub fn tooltip(self) -> &'static str {
        match self {
            Self::Signed => "Signed (Two's Complement) — click to switch to Unsigned",
            Self::Unsigned => "Unsigned — click to switch to Signed",
        }
    }
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub enum CalcError {
    Empty,
    Syntax(String),
    DivisionByZero,
    Domain(String),
    Overflow(String),
}

impl fmt::Display for CalcError {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        match self {
            Self::Empty => write!(f, "Empty expression"),
            Self::Syntax(msg) => write!(f, "{msg}"),
            Self::DivisionByZero => write!(f, "Division by zero"),
            Self::Domain(msg) => write!(f, "{msg}"),
            Self::Overflow(msg) => write!(f, "{msg}"),
        }
    }
}

impl std::error::Error for CalcError {}

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct HistoryEntry {
    pub mode: CalcMode,
    pub prog_base: Option<NumBase>,
    pub expression: String,
    pub display_result: String,
    pub raw_result: String,
}
