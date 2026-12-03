use std::collections::BTreeMap;
use std::path::Path;

use crate::config::Config;
use crate::dsp::AudioMode;
use crate::input::{FilterOutcome, InspectedDevice, current_username, inspect_all_devices};
use crate::sample_pack::pack_has_config;

const GREEN: &str = "\x1b[1;32m";
const YELLOW: &str = "\x1b[1;33m";
const CYAN: &str = "\x1b[1;36m";
const RED: &str = "\x1b[1;31m";
const BLUE: &str = "\x1b[1;34m";
const DIM: &str = "\x1b[2m";
const BOLD: &str = "\x1b[1m";
const RESET: &str = "\x1b[0m";

const W_NAME: usize = 42;
const W_PATH: usize = 8;
const W_TYPE: usize = 20;
const LINE_W: usize = 96;

fn classify_type_and_color(dev: &InspectedDevice) -> (String, &'static str) {
    let mut parts: Vec<&'static str> = Vec::new();
    if dev.is_touchpad {
        parts.push("TOUCHPAD");
    }
    if dev.is_touchscreen {
        parts.push("TOUCHSCREEN");
    }
    if dev.is_tablet {
        parts.push("TABLET");
    }
    if dev.is_keyboard {
        parts.push("KEYBOARD");
    }
    if dev.is_mouse {
        parts.push("MOUSE");
    }
    if dev.is_gamepad {
        parts.push("GAMEPAD");
    }

    if parts.is_empty() {
        if dev.has_typing_keys {
            parts.push("KEYPAD");
        } else if dev.has_btn_left {
            parts.push("BUTTONS");
        } else if dev.has_any_key {
            parts.push("SYSTEM");
        } else if dev.has_ev_abs {
            parts.push("SENSOR");
        } else {
            parts.push("OTHER");
        }
    }

    let color = if dev.is_touchpad {
        YELLOW
    } else if dev.is_keyboard || dev.has_typing_keys {
        GREEN
    } else if dev.is_mouse {
        CYAN
    } else {
        DIM
    };

    (parts.join(" + "), color)
}

fn truncate_chars(text: &str, max_chars: usize) -> String {
    let count = text.chars().count();
    if count <= max_chars {
        return text.to_owned();
    }
    let mut out: String = text.chars().take(max_chars.saturating_sub(1)).collect();
    out.push('…');
    out
}

fn header_audio_label(cfg: &Config) -> String {
    match cfg.audio_mode() {
        AudioMode::Soundpack => {
            let installed = cfg
                .effective_soundpack_path()
                .ok()
                .is_some_and(|p| pack_has_config(&p));
            if installed {
                format!("pack: {}", cfg.audio.soundpack)
            } else {
                format!("pack: {} (fallback: {})", cfg.audio.soundpack, cfg.audio.preset)
            }
        }
        AudioMode::Procedural => format!("procedural: {}", cfg.audio.preset),
    }
}

pub fn run_inspect(cfg: &Config) -> Result<(), String> {
    let report = inspect_all_devices(cfg)?;
    let devices = report.devices;

    if devices.is_empty() {
        let user = current_username();
        println!("\n{RED}No readable input devices found.{RESET}");
        if report.permission_denied > 0 {
            println!(
                "{YELLOW}{} /dev/input/event* device(s) denied access (EACCES).{RESET}",
                report.permission_denied
            );
        }
        println!("Check connected devices and this session's input-device permissions.");
        println!("If input group access is missing: {CYAN}sudo usermod -aG input {user}{RESET}");
        println!("Then log out and log back in.");
        return Err("No readable /dev/input/event* devices".to_owned());
    }

    let rule = "─".repeat(LINE_W);
    let version = env!("CARGO_PKG_VERSION");
    let audio_info = truncate_chars(&header_audio_label(cfg), 44);

    println!("\n{BLUE}{rule}{RESET}");
    println!(
        " {BOLD}DUSKY CLICK DEVICE INSPECTOR{RESET}     {DIM}v{version} │ {audio_info} │ mouse: {}{RESET}",
        if cfg.devices.enable_mouse_sounds { "on" } else { "off" }
    );
    println!("{BLUE}{rule}{RESET}");
    println!(
        " {BOLD}{:<W_NAME$}{RESET} │ {BOLD}{:<W_PATH$}{RESET} │ {BOLD}{:<W_TYPE$}{RESET} │ {BOLD}DUSKY CLICK{RESET}",
        "DEVICE", "PATH", "TYPE"
    );
    println!("{BLUE}{rule}{RESET}");

    let mut type_counts: BTreeMap<String, usize> = BTreeMap::new();
    let mut monitored = 0usize;
    let mut filtered = 0usize;
    let mut ignored = 0usize;

    for dev in &devices {
        let (dev_type, color) = classify_type_and_color(dev);
        let event_name = Path::new(&dev.path)
            .file_name()
            .and_then(|s| s.to_str())
            .unwrap_or(&dev.path);
        let display_name = truncate_chars(&dev.name, W_NAME);
        let display_type = truncate_chars(&dev_type, W_TYPE);

        let status_cell = match &dev.outcome {
            FilterOutcome::Monitored => {
                monitored += 1;
                format!("{GREEN}▶ monitored{RESET}")
            }
            FilterOutcome::FilteredKeyword(kw) => {
                filtered += 1;
                format!("{YELLOW}✗ keyword: \"{kw}\"{RESET}")
            }
            FilterOutcome::FilteredTouchpad(src) => {
                filtered += 1;
                format!("{YELLOW}✗ {} touchpad{RESET}", src.as_str())
            }
            FilterOutcome::FilteredMouse => {
                filtered += 1;
                format!("{YELLOW}✗ mouse disabled{RESET}")
            }
            FilterOutcome::IgnoredNoEvKey => {
                ignored += 1;
                format!("{DIM}— no EV_KEY{RESET}")
            }
            FilterOutcome::IgnoredNonTyping => {
                ignored += 1;
                format!("{DIM}— non-typing{RESET}")
            }
            FilterOutcome::IgnoredTouchscreen => {
                ignored += 1;
                format!("{DIM}— touchscreen{RESET}")
            }
            FilterOutcome::IgnoredTablet => {
                ignored += 1;
                format!("{DIM}— tablet{RESET}")
            }
            FilterOutcome::IgnoredGamepad => {
                ignored += 1;
                format!("{DIM}— gamepad{RESET}")
            }
        };

        println!(
            " {color}{display_name:<W_NAME$}{RESET} │ {event_name:<W_PATH$} │ {color}{display_type:<W_TYPE$}{RESET} │ {status_cell}"
        );

        let primary = dev_type.split(" + ").next().unwrap_or("OTHER").to_owned();
        *type_counts.entry(primary).or_insert(0) += 1;
    }

    println!("{BLUE}{rule}{RESET}");

    let type_summary = type_counts
        .iter()
        .map(|(k, v)| format!("{k}: {v}"))
        .collect::<Vec<_>>()
        .join(" │ ");
    println!(" {DIM}{type_summary}{RESET}");
    println!(
        " {DIM}Configured Dusky Click: {monitored} monitored, {filtered} filtered, {ignored} ignored ({} total){RESET}",
        devices.len()
    );

    if report.permission_denied > 0 {
        let user = current_username();
        println!(
            " {YELLOW}[WARN] {} /dev/input/event* device(s) skipped (permission denied).{RESET}",
            report.permission_denied
        );
        println!(
            " {DIM}If expected keyboards are missing: sudo usermod -aG input {user} (then re-login).{RESET}"
        );
    }
    println!();

    Ok(())
}
