use std::io::{self, Write};
use std::os::fd::RawFd;
use std::path::Path;
use std::thread;
use std::time::Duration;

use crate::audio::AudioEngine;
use crate::config::Config;
use crate::dsp::{KeyAction, KeyClass};

const C_RESET: &str = "\x1b[0m";
const C_CYAN: &str = "\x1b[1;36m";
const C_GREEN: &str = "\x1b[1;32m";
const C_MAGENTA: &str = "\x1b[1;35m";
const C_RED: &str = "\x1b[1;31m";
const C_YELLOW: &str = "\x1b[1;33m";
const C_WHITE: &str = "\x1b[1;37m";
const C_GREY: &str = "\x1b[1;30m";
const C_INVERSE: &str = "\x1b[7m";
const CLR_EOL: &str = "\x1b[K";
const CLR_EOS: &str = "\x1b[J";
const CURSOR_HOME: &str = "\x1b[H";
const CURSOR_HIDE: &str = "\x1b[?25l";
const CURSOR_SHOW: &str = "\x1b[?25h";
const ALT_SCREEN_ON: &str = "\x1b[?1049h";
const ALT_SCREEN_OFF: &str = "\x1b[?1049l";
const MOUSE_ON: &str = "\x1b[?1000h\x1b[?1002h\x1b[?1006h";
const MOUSE_OFF: &str = "\x1b[?1000l\x1b[?1002l\x1b[?1006l";

const TABS: [&str; 4] = ["Audio", "Synthesis", "Devices", "Advanced"];
const SAMPLE_RATES: [u32; 2] = [44_100, 48_000];
const BUFFER_SIZES: [u32; 4] = [64, 128, 256, 512];
const MAX_VOICE_OPTS: [usize; 4] = [8, 16, 24, 32];
const IDLE_SUSPEND_OPTS: [u32; 6] = [0, 500, 1_000, 3_000, 5_000, 10_000];

const ITEM_PADDING: usize = 28;
const ADJUST_COL_THRESHOLD: u16 = 34;

#[derive(Clone, Copy, PartialEq, Eq)]
enum ViewMode {
    Main,
    Keywords,
    AddKeyword,
}

#[derive(Clone, Copy)]
enum FieldId {
    Preset,
    Volume,
    SampleRate,
    BufferSize,
    MaxVoices,
    StereoWidth,
    IdleSuspend,
    EnableKeyRelease,
    ReleaseVolume,
    Randomization,
    StabilizerDepth,
    EnableTrackpads,
    AutoDetectTouchpads,
    EnableMouse,
    ExcludedKeywordsMenu,
    Notifications,
    DebugMode,
    StateFileInfo,
}

struct ItemDef {
    label: &'static str,
    field: FieldId,
}

const TAB_ITEMS: [&[ItemDef]; 4] = [
    &[
        ItemDef { label: "Sound Preset", field: FieldId::Preset },
        ItemDef { label: "Master Volume", field: FieldId::Volume },
        ItemDef { label: "Sample Rate (Hz)", field: FieldId::SampleRate },
        ItemDef { label: "Buffer Size (samples)", field: FieldId::BufferSize },
        ItemDef { label: "Max Polyphony", field: FieldId::MaxVoices },
        ItemDef { label: "Stereo Width", field: FieldId::StereoWidth },
        ItemDef { label: "Idle Suspend (ms)", field: FieldId::IdleSuspend },
    ],
    &[
        ItemDef { label: "Key-Up Release Sound", field: FieldId::EnableKeyRelease },
        ItemDef { label: "Release Volume Scale", field: FieldId::ReleaseVolume },
        ItemDef { label: "Stroke Randomization", field: FieldId::Randomization },
        ItemDef { label: "Stabilizer Depth", field: FieldId::StabilizerDepth },
    ],
    &[
        ItemDef { label: "Trackpad Sounds", field: FieldId::EnableTrackpads },
        ItemDef { label: "Auto-Detect Touchpads", field: FieldId::AutoDetectTouchpads },
        ItemDef { label: "Mouse Click Sounds", field: FieldId::EnableMouse },
        ItemDef { label: "Excluded Keywords", field: FieldId::ExcludedKeywordsMenu },
    ],
    &[
        ItemDef { label: "Desktop Notifications", field: FieldId::Notifications },
        ItemDef { label: "Debug Latency Output", field: FieldId::DebugMode },
        ItemDef { label: "State File Path", field: FieldId::StateFileInfo },
    ],
];

struct TerminalGuard {
    orig_termios: libc::termios,
    sig_fd: RawFd,
}

impl TerminalGuard {
    fn enter() -> Result<Self, String> {
        let stdin_tty = unsafe { libc::isatty(libc::STDIN_FILENO) } == 1;
        let stdout_tty = unsafe { libc::isatty(libc::STDOUT_FILENO) } == 1;
        if !stdin_tty || !stdout_tty {
            return Err("Interactive TTY required for dusky_click tui".to_owned());
        }

        let mut orig: libc::termios = unsafe { std::mem::zeroed() };
        if unsafe { libc::tcgetattr(libc::STDIN_FILENO, &mut orig) } != 0 {
            return Err(format!("tcgetattr failed: {}", io::Error::last_os_error()));
        }

        let mut raw = orig;
        raw.c_lflag &= !(libc::ICANON | libc::ECHO);
        raw.c_cc[libc::VMIN] = 1;
        raw.c_cc[libc::VTIME] = 0;

        if unsafe { libc::tcsetattr(libc::STDIN_FILENO, libc::TCSAFLUSH, &raw) } != 0 {
            return Err(format!("tcsetattr failed: {}", io::Error::last_os_error()));
        }

        // Handle SIGWINCH, SIGINT, SIGTERM via signalfd for clean resize and exit.
        let mut mask: libc::sigset_t = unsafe { std::mem::zeroed() };
        unsafe {
            libc::sigemptyset(&mut mask);
            libc::sigaddset(&mut mask, libc::SIGWINCH);
            libc::sigaddset(&mut mask, libc::SIGINT);
            libc::sigaddset(&mut mask, libc::SIGTERM);
            libc::pthread_sigmask(libc::SIG_BLOCK, &mask, std::ptr::null_mut());
        }
        let sig_fd =
            unsafe { libc::signalfd(-1, &mask, libc::SFD_NONBLOCK | libc::SFD_CLOEXEC) };
        if sig_fd < 0 {
            unsafe {
                libc::tcsetattr(libc::STDIN_FILENO, libc::TCSAFLUSH, &orig);
            }
            return Err(format!("signalfd failed: {}", io::Error::last_os_error()));
        }

        let mut out = io::stdout().lock();
        let _ = write!(out, "{ALT_SCREEN_ON}{MOUSE_ON}{CURSOR_HIDE}{CURSOR_HOME}");
        let _ = out.flush();

        Ok(Self {
            orig_termios: orig,
            sig_fd,
        })
    }
}

impl Drop for TerminalGuard {
    fn drop(&mut self) {
        let mut out = io::stdout().lock();
        let _ = write!(out, "{MOUSE_OFF}{CURSOR_SHOW}{C_RESET}{ALT_SCREEN_OFF}");
        let _ = out.flush();
        unsafe {
            libc::tcsetattr(libc::STDIN_FILENO, libc::TCSAFLUSH, &self.orig_termios);
            if self.sig_fd >= 0 {
                libc::close(self.sig_fd);
            }
            let mut empty: libc::sigset_t = std::mem::zeroed();
            libc::sigemptyset(&mut empty);
            libc::pthread_sigmask(libc::SIG_SETMASK, &empty, std::ptr::null_mut());
        }
    }
}

fn terminal_size() -> (usize, usize) {
    let mut ws: libc::winsize = unsafe { std::mem::zeroed() };
    if unsafe { libc::ioctl(libc::STDOUT_FILENO, libc::TIOCGWINSZ, &mut ws) } == 0
        && ws.ws_col > 0
        && ws.ws_row > 0
    {
        (ws.ws_col as usize, ws.ws_row as usize)
    } else {
        (80, 24)
    }
}

fn cycle_slice<T: Copy + PartialEq>(opts: &[T], current: T, dir: i32) -> T {
    let len = opts.len() as i32;
    if len == 0 {
        return current;
    }
    let idx = opts.iter().position(|&v| v == current).map(|i| i as i32);
    let next = match idx {
        Some(i) => ((i + dir) % len + len) % len,
        None => if dir >= 0 { 0 } else { len - 1 },
    };
    opts[next as usize]
}

fn step_f32(current: f32, dir: i32, step: f32, min: f32, max: f32) -> f32 {
    let v = (current + dir as f32 * step).clamp(min, max);
    (v * 100.0).round() / 100.0
}

enum InputEvent {
    Up,
    Down,
    Left,
    Right,
    Tab,
    BackTab,
    Enter,
    Backspace,
    Delete,
    Esc,
    Char(char),
    MouseClick { button: u16, x: u16, y: u16 },
    MouseWheel(i32),
}

fn read_byte_timeout(timeout_ms: i32) -> Option<u8> {
    let mut pfd = libc::pollfd {
        fd: libc::STDIN_FILENO,
        events: libc::POLLIN,
        revents: 0,
    };
    let rc = unsafe { libc::poll(&mut pfd, 1, timeout_ms) };
    if rc <= 0 || (pfd.revents & libc::POLLIN) == 0 {
        return None;
    }
    let mut b = 0u8;
    let n = unsafe { libc::read(libc::STDIN_FILENO, (&mut b as *mut u8).cast(), 1) };
    if n == 1 { Some(b) } else { None }
}

fn parse_input_event(first: u8) -> Option<InputEvent> {
    match first {
        0x03 => Some(InputEvent::Char('\x03')),
        b'\t' => Some(InputEvent::Tab),
        b'\r' | b'\n' => Some(InputEvent::Enter),
        0x7f | 0x08 => Some(InputEvent::Backspace),
        0x1b => {
            let Some(second) = read_byte_timeout(45) else {
                return Some(InputEvent::Esc);
            };
            if second == b'[' || second == b'O' {
                let mut seq = Vec::with_capacity(24);
                seq.push(second);
                while let Some(ch) = read_byte_timeout(35) {
                    seq.push(ch);
                    if ch.is_ascii_alphabetic() || ch == b'~' {
                        break;
                    }
                    if seq.len() >= 32 {
                        break;
                    }
                }
                if seq.starts_with(b"[<") && (seq.ends_with(b"M") || seq.ends_with(b"m")) {
                    let is_press = seq.ends_with(b"M");
                    let body = std::str::from_utf8(&seq[2..seq.len() - 1]).ok()?;
                    let mut parts = body.split(';');
                    let button: u16 = parts.next()?.parse().ok()?;
                    let x: u16 = parts.next()?.parse().ok()?;
                    let y: u16 = parts.next()?.parse().ok()?;
                    if button == 64 {
                        return Some(InputEvent::MouseWheel(-1));
                    }
                    if button == 65 {
                        return Some(InputEvent::MouseWheel(1));
                    }
                    if is_press && (button == 0 || button == 2) {
                        return Some(InputEvent::MouseClick { button, x, y });
                    }
                    return None;
                }
                match seq.as_slice() {
                    b"[A" | b"OA" => Some(InputEvent::Up),
                    b"[B" | b"OB" => Some(InputEvent::Down),
                    b"[C" | b"OC" => Some(InputEvent::Right),
                    b"[D" | b"OD" => Some(InputEvent::Left),
                    b"[Z" => Some(InputEvent::BackTab),
                    b"[3~" => Some(InputEvent::Delete),
                    _ => None,
                }
            } else {
                Some(InputEvent::Esc)
            }
        }
        b if b.is_ascii() => Some(InputEvent::Char(b as char)),
        _ => None,
    }
}

struct TuiState<'a> {
    config_path: &'a Path,
    cfg: Config,
    tab: usize,
    row: usize,
    kw_row: usize,
    view: ViewMode,
    input_buf: String,
    status_msg: String,
    daemon_running: bool,
    preview_audio: Option<AudioEngine>,
    tab_zones: Vec<(u16, u16)>,
}

impl<'a> TuiState<'a> {
    fn new(config_path: &'a Path, cfg: Config) -> Self {
        let daemon_running = crate::daemon_is_running();
        Self {
            config_path,
            cfg,
            tab: 0,
            row: 0,
            kw_row: 0,
            view: ViewMode::Main,
            input_buf: String::new(),
            status_msg: String::from("Ready"),
            daemon_running,
            preview_audio: None,
            tab_zones: Vec::new(),
        }
    }

    fn refresh_daemon_state(&mut self) {
        self.daemon_running = crate::daemon_is_running();
        if self.daemon_running && self.preview_audio.is_some() {
            // Never hold a second PipeWire stream while daemon is active (avoids double clicks).
            self.preview_audio = None;
        }
    }

    fn persist_and_sync(&mut self, format_changed: bool, audition_single: bool) {
        self.cfg.sanitize();
        if let Err(err) = self.cfg.save_atomic(self.config_path) {
            self.status_msg = format!("Save failed: {err}");
            return;
        }

        self.refresh_daemon_state();
        if self.daemon_running {
            match crate::reload_daemon_quiet() {
                Ok(true) => self.status_msg = "Saved & live-reloaded running daemon".to_owned(),
                _ => {
                    self.daemon_running = false;
                    self.status_msg = "Saved configuration".to_owned();
                }
            }
            return;
        }

        self.status_msg = "Saved configuration (daemon stopped)".to_owned();
        if format_changed {
            self.preview_audio = None;
        }
        if audition_single {
            self.ensure_preview_audio();
            if let Some(audio) = self.preview_audio.as_ref() {
                audio.update_params(self.cfg.to_dsp_params(), false);
                audio.trigger_preview(30, KeyClass::Alpha, KeyAction::Press);
            }
        }
    }

    fn ensure_preview_audio(&mut self) {
        if self.daemon_running || self.preview_audio.is_some() {
            return;
        }
        match AudioEngine::new("Dusky Click Preview", &self.cfg) {
            Ok(engine) => self.preview_audio = Some(engine),
            Err(err) => self.status_msg = format!("Preview unavailable: {err}"),
        }
    }

    fn audition_burst(&mut self) {
        self.refresh_daemon_state();
        if self.daemon_running {
            self.status_msg = "Daemon is running — type anywhere to hear live changes!".to_owned();
            return;
        }
        self.ensure_preview_audio();
        let Some(audio) = self.preview_audio.as_ref() else {
            return;
        };
        audio.update_params(self.cfg.to_dsp_params(), false);
        let release = self.cfg.synthesis.enable_key_release;
        let sequence = [
            (30u16, KeyClass::Alpha, 55u64),
            (31, KeyClass::Alpha, 50),
            (32, KeyClass::Alpha, 60),
            (57, KeyClass::Space, 75),
            (28, KeyClass::EnterBackspace, 0),
        ];
        for (code, class, pause_ms) in sequence {
            audio.trigger_preview(code, class, KeyAction::Press);
            if release {
                thread::sleep(Duration::from_millis(24));
                audio.trigger_preview(code, class, KeyAction::Release);
            }
            if pause_ms > 0 {
                thread::sleep(Duration::from_millis(pause_ms));
            }
        }
        self.status_msg = format!("Previewed preset '{}'", self.cfg.audio.preset);
    }

    fn adjust_current(&mut self, dir: i32) {
        let items = TAB_ITEMS[self.tab];
        if self.row >= items.len() {
            return;
        }
        let field = items[self.row].field;
        let mut format_changed = false;
        let mut audition = false;

        match field {
            FieldId::Preset => {
                let next = self.cfg.preset_id().cycle(dir);
                self.cfg.audio.preset = next.as_str().to_owned();
                audition = true;
            }
            FieldId::Volume => {
                self.cfg.audio.volume = step_f32(self.cfg.audio.volume, dir, 0.05, 0.05, 1.50);
                audition = true;
            }
            FieldId::SampleRate => {
                self.cfg.audio.sample_rate =
                    cycle_slice(&SAMPLE_RATES, self.cfg.audio.sample_rate, dir);
                format_changed = true;
            }
            FieldId::BufferSize => {
                self.cfg.audio.buffer_size =
                    cycle_slice(&BUFFER_SIZES, self.cfg.audio.buffer_size, dir);
                format_changed = true;
            }
            FieldId::MaxVoices => {
                self.cfg.audio.max_voices =
                    cycle_slice(&MAX_VOICE_OPTS, self.cfg.audio.max_voices, dir);
            }
            FieldId::StereoWidth => {
                self.cfg.audio.stereo_width =
                    step_f32(self.cfg.audio.stereo_width, dir, 0.05, 0.0, 1.0);
                audition = true;
            }
            FieldId::IdleSuspend => {
                self.cfg.audio.idle_suspend_ms =
                    cycle_slice(&IDLE_SUSPEND_OPTS, self.cfg.audio.idle_suspend_ms, dir);
            }
            FieldId::EnableKeyRelease => {
                self.cfg.synthesis.enable_key_release = !self.cfg.synthesis.enable_key_release;
                audition = true;
            }
            FieldId::ReleaseVolume => {
                self.cfg.synthesis.release_volume =
                    step_f32(self.cfg.synthesis.release_volume, dir, 0.05, 0.10, 0.80);
                audition = true;
            }
            FieldId::Randomization => {
                self.cfg.synthesis.randomization =
                    step_f32(self.cfg.synthesis.randomization, dir, 0.05, 0.0, 1.0);
                audition = true;
            }
            FieldId::StabilizerDepth => {
                self.cfg.synthesis.stabilizer_depth =
                    step_f32(self.cfg.synthesis.stabilizer_depth, dir, 0.05, 0.50, 1.50);
                audition = true;
            }
            FieldId::EnableTrackpads => {
                self.cfg.devices.enable_trackpad_sounds = !self.cfg.devices.enable_trackpad_sounds;
            }
            FieldId::AutoDetectTouchpads => {
                self.cfg.devices.auto_detect_touchpads = !self.cfg.devices.auto_detect_touchpads;
            }
            FieldId::EnableMouse => {
                self.cfg.devices.enable_mouse_sounds = !self.cfg.devices.enable_mouse_sounds;
            }
            FieldId::ExcludedKeywordsMenu => {
                self.view = ViewMode::Keywords;
                self.kw_row = 0;
                return;
            }
            FieldId::Notifications => {
                self.cfg.general.notifications = !self.cfg.general.notifications;
            }
            FieldId::DebugMode => {
                self.cfg.general.debug = !self.cfg.general.debug;
            }
            FieldId::StateFileInfo => {
                self.status_msg = "Edit state_file in config.toml to override default path".to_owned();
                return;
            }
        }

        self.persist_and_sync(format_changed, audition);
    }

    fn reset_current_tab(&mut self) {
        let def = Config::default();
        let mut format_changed = false;
        match self.tab {
            0 => {
                format_changed = self.cfg.stream_format_changed(&def);
                self.cfg.audio = def.audio;
            }
            1 => self.cfg.synthesis = def.synthesis,
            2 => self.cfg.devices = def.devices,
            3 => self.cfg.general = def.general,
            _ => {}
        }
        self.persist_and_sync(format_changed, false);
        self.status_msg = format!("Reset '{}' tab to defaults", TABS[self.tab]);
    }

    fn toggle_daemon(&mut self) {
        // Drop preview audio first so PipeWire doesn't briefly hold two streams.
        self.preview_audio = None;
        match crate::toggle_daemon_quiet(self.config_path) {
            Ok(started) => {
                self.daemon_running = started;
                self.status_msg = if started {
                    format!("Daemon started (preset: {})", self.cfg.audio.preset)
                } else {
                    "Daemon stopped".to_owned()
                };
            }
            Err(err) => {
                self.daemon_running = crate::daemon_is_running();
                self.status_msg = format!("Toggle error: {err}");
            }
        }
    }

    fn format_field_value(&self, field: FieldId) -> String {
        match field {
            FieldId::Preset => {
                let p = self.cfg.preset_id();
                format!("{C_WHITE}{}{C_RESET} {C_GREY}({}){C_RESET}", p.as_str(), p.description())
            }
            FieldId::Volume => format!("{C_WHITE}{:.0}%{C_RESET}", self.cfg.audio.volume * 100.0),
            FieldId::SampleRate => format!("{C_WHITE}{} Hz{C_RESET}", self.cfg.audio.sample_rate),
            FieldId::BufferSize => {
                let ms = self.cfg.audio.buffer_size as f32 / self.cfg.audio.sample_rate as f32
                    * 1000.0;
                format!("{C_WHITE}{}{C_RESET} {C_GREY}(~{ms:.1} ms){C_RESET}", self.cfg.audio.buffer_size)
            }
            FieldId::MaxVoices => format!("{C_WHITE}{}{C_RESET}", self.cfg.audio.max_voices),
            FieldId::StereoWidth => {
                format!("{C_WHITE}{:.0}%{C_RESET}", self.cfg.audio.stereo_width * 100.0)
            }
            FieldId::IdleSuspend => {
                if self.cfg.audio.idle_suspend_ms == 0 {
                    format!("{C_GREEN}OFF (always warm){C_RESET}")
                } else {
                    format!("{C_WHITE}{} ms{C_RESET}", self.cfg.audio.idle_suspend_ms)
                }
            }
            FieldId::EnableKeyRelease => fmt_bool(self.cfg.synthesis.enable_key_release),
            FieldId::ReleaseVolume => {
                format!("{C_WHITE}{:.0}%{C_RESET}", self.cfg.synthesis.release_volume * 100.0)
            }
            FieldId::Randomization => {
                format!("{C_WHITE}{:.0}%{C_RESET}", self.cfg.synthesis.randomization * 100.0)
            }
            FieldId::StabilizerDepth => {
                format!("{C_WHITE}{:.2}x{C_RESET}", self.cfg.synthesis.stabilizer_depth)
            }
            FieldId::EnableTrackpads => fmt_bool(self.cfg.devices.enable_trackpad_sounds),
            FieldId::AutoDetectTouchpads => fmt_bool(self.cfg.devices.auto_detect_touchpads),
            FieldId::EnableMouse => fmt_bool(self.cfg.devices.enable_mouse_sounds),
            FieldId::ExcludedKeywordsMenu => format!(
                "{C_YELLOW}[+] Edit ({} entries)...{C_RESET}",
                self.cfg.devices.excluded_keywords.len()
            ),
            FieldId::Notifications => fmt_bool(self.cfg.general.notifications),
            FieldId::DebugMode => fmt_bool(self.cfg.general.debug),
            FieldId::StateFileInfo => {
                let path = self
                    .cfg
                    .effective_state_path()
                    .map(|p| p.display().to_string())
                    .unwrap_or_else(|_| "<unresolved>".to_owned());
                format!("{C_GREY}{path}{C_RESET}")
            }
        }
    }

    fn draw(&mut self) {
        let (cols, _rows) = terminal_size();
        let inner_w = cols.saturating_sub(2).clamp(48, 84);
        let h_line = "─".repeat(inner_w);
        let mut buf = String::with_capacity(4096);

        buf.push_str(CURSOR_HOME);
        buf.push_str(&format!("{C_MAGENTA}┌{h_line}┐{C_RESET}{CLR_EOL}\n"));

        let title = format!("Dusky Click Configurator v{}", env!("CARGO_PKG_VERSION"));
        let status_plain = if self.daemon_running {
            "[RUNNING]"
        } else {
            "[STOPPED]"
        };
        let status_ansi = if self.daemon_running {
            format!("{C_GREEN}{status_plain}{C_RESET}")
        } else {
            format!("{C_RED}{status_plain}{C_RESET}")
        };
        let header_vis = title.len() + 2 + status_plain.len();
        let lpad = inner_w.saturating_sub(header_vis) / 2;
        let rpad = inner_w.saturating_sub(header_vis + lpad);
        buf.push_str(&format!(
            "{C_MAGENTA}│{}{C_WHITE}{title}{C_RESET}  {status_ansi}{}{C_MAGENTA}│{C_RESET}{CLR_EOL}\n",
            " ".repeat(lpad),
            " ".repeat(rpad)
        ));

        match self.view {
            ViewMode::Main => {
                self.tab_zones.clear();
                let mut tab_line = format!("{C_MAGENTA}│ ");
                let mut col: u16 = 3;
                let mut used = 1usize;

                for (i, name) in TABS.iter().enumerate() {
                    let chunk_len = name.len() + 4;
                    if used + chunk_len >= inner_w {
                        break;
                    }
                    let start = col;
                    if i == self.tab {
                        tab_line.push_str(&format!(
                            "{C_CYAN}{C_INVERSE} {name} {C_RESET}{C_MAGENTA}│ "
                        ));
                    } else {
                        tab_line.push_str(&format!("{C_GREY} {name} {C_MAGENTA}│ "));
                    }
                    self.tab_zones.push((start, start + name.len() as u16 + 1));
                    col += chunk_len as u16;
                    used += chunk_len;
                }
                let pad = inner_w.saturating_sub(used);
                tab_line.push_str(&" ".repeat(pad));
                tab_line.push_str(&format!("{C_MAGENTA}│{C_RESET}{CLR_EOL}\n"));
                buf.push_str(&tab_line);
                buf.push_str(&format!("{C_MAGENTA}└{h_line}┘{C_RESET}{CLR_EOL}\n\n"));

                let items = TAB_ITEMS[self.tab];
                for (idx, item) in items.iter().enumerate() {
                    let val = self.format_field_value(item.field);
                    if idx == self.row {
                        buf.push_str(&format!(
                            " {C_CYAN}➤ {C_INVERSE}{:<ITEM_PADDING$}{C_RESET} : {val}{CLR_EOL}\n",
                            item.label
                        ));
                    } else {
                        buf.push_str(&format!(
                            "   {:<ITEM_PADDING$} : {val}{CLR_EOL}\n",
                            item.label
                        ));
                    }
                }
                for _ in items.len()..9 {
                    buf.push_str(&format!("{CLR_EOL}\n"));
                }

                buf.push_str(&format!(
                    "\n{C_CYAN} [Tab] Category  [←/→ h/l] Adjust  [p] Preview  [t] Toggle Daemon  [r] Reset  [q] Quit{C_RESET}{CLR_EOL}\n"
                ));
            }

            ViewMode::Keywords | ViewMode::AddKeyword => {
                let crumb = " « Back to Devices  (Excluded Keywords)";
                let pad = inner_w.saturating_sub(crumb.chars().count());
                buf.push_str(&format!(
                    "{C_MAGENTA}│{C_CYAN}{crumb}{C_RESET}{}{C_MAGENTA}│{C_RESET}{CLR_EOL}\n",
                    " ".repeat(pad)
                ));
                buf.push_str(&format!("{C_MAGENTA}└{h_line}┘{C_RESET}{CLR_EOL}\n\n"));

                if self.cfg.devices.excluded_keywords.is_empty() {
                    buf.push_str(&format!("   {C_GREY}(no excluded keywords){C_RESET}{CLR_EOL}\n"));
                } else {
                    for (idx, kw) in self.cfg.devices.excluded_keywords.iter().enumerate() {
                        if idx == self.kw_row && self.view == ViewMode::Keywords {
                            buf.push_str(&format!(
                                " {C_CYAN}➤ {C_INVERSE} {kw:<32} {C_RESET}{CLR_EOL}\n"
                            ));
                        } else {
                            buf.push_str(&format!("    {C_WHITE}{kw}{C_RESET}{CLR_EOL}\n"));
                        }
                    }
                }

                if self.view == ViewMode::AddKeyword {
                    buf.push_str(&format!(
                        "\n {C_YELLOW}Add keyword:{C_RESET} {C_WHITE}{}{C_CYAN}_{C_RESET}{CLR_EOL}\n",
                        self.input_buf
                    ));
                } else {
                    buf.push_str(&format!("\n{CLR_EOL}\n"));
                }

                for _ in self.cfg.devices.excluded_keywords.len()..7 {
                    buf.push_str(&format!("{CLR_EOL}\n"));
                }

                if self.view == ViewMode::AddKeyword {
                    buf.push_str(&format!(
                        "\n{C_CYAN} [Enter] Confirm  [Backspace] Erase  [Esc] Cancel{C_RESET}{CLR_EOL}\n"
                    ));
                } else {
                    buf.push_str(&format!(
                        "\n{C_CYAN} [a] Add Keyword  [d/Del] Remove Selected  [Esc/←] Back  [q] Quit{C_RESET}{CLR_EOL}\n"
                    ));
                }
            }
        }

        buf.push_str(&format!(
            "{C_GREY} Status: {C_WHITE}{}{C_RESET}{CLR_EOL}\n",
            self.status_msg
        ));
        buf.push_str(&format!(
            "{C_GREY} Config: {C_WHITE}{}{C_RESET}{CLR_EOL}{CLR_EOS}",
            self.config_path.display()
        ));

        let mut out = io::stdout().lock();
        let _ = out.write_all(buf.as_bytes());
        let _ = out.flush();
    }

    fn handle_event(&mut self, ev: InputEvent) -> bool {
        match self.view {
            ViewMode::AddKeyword => match ev {
                InputEvent::Esc | InputEvent::Char('\x03') => {
                    self.input_buf.clear();
                    self.view = ViewMode::Keywords;
                }
                InputEvent::Backspace => {
                    self.input_buf.pop();
                }
                InputEvent::Enter => {
                    let trimmed = self.input_buf.trim().to_owned();
                    if !trimmed.is_empty() {
                        self.cfg.devices.excluded_keywords.push(trimmed);
                        self.persist_and_sync(false, false);
                        self.kw_row = self.cfg.devices.excluded_keywords.len().saturating_sub(1);
                    }
                    self.input_buf.clear();
                    self.view = ViewMode::Keywords;
                }
                InputEvent::Char(c) if !c.is_control() && self.input_buf.len() < 48 => {
                    self.input_buf.push(c);
                }
                _ => {}
            },

            ViewMode::Keywords => match ev {
                InputEvent::Esc | InputEvent::Left | InputEvent::BackTab => {
                    self.view = ViewMode::Main;
                }
                InputEvent::Char('q' | 'Q' | '\x03') => return false,
                InputEvent::Up | InputEvent::Char('k' | 'K') => {
                    let n = self.cfg.devices.excluded_keywords.len();
                    if n > 0 {
                        self.kw_row = (self.kw_row + n - 1) % n;
                    }
                }
                InputEvent::Down | InputEvent::Char('j' | 'J') => {
                    let n = self.cfg.devices.excluded_keywords.len();
                    if n > 0 {
                        self.kw_row = (self.kw_row + 1) % n;
                    }
                }
                InputEvent::Char('a' | 'A') => {
                    self.input_buf.clear();
                    self.view = ViewMode::AddKeyword;
                }
                InputEvent::Char('d' | 'D') | InputEvent::Backspace | InputEvent::Delete => {
                    if self.kw_row < self.cfg.devices.excluded_keywords.len() {
                        self.cfg.devices.excluded_keywords.remove(self.kw_row);
                        if self.kw_row > 0
                            && self.kw_row >= self.cfg.devices.excluded_keywords.len()
                        {
                            self.kw_row -= 1;
                        }
                        self.persist_and_sync(false, false);
                    }
                }
                InputEvent::MouseClick { y: 3, .. } => {
                    self.view = ViewMode::Main;
                }
                _ => {}
            },

            ViewMode::Main => {
                let count = TAB_ITEMS[self.tab].len();
                match ev {
                    InputEvent::Char('q' | 'Q' | '\x03') => return false,
                    InputEvent::Up | InputEvent::Char('k' | 'K') => {
                        self.row = (self.row + count - 1) % count;
                    }
                    InputEvent::Down | InputEvent::Char('j' | 'J') => {
                        self.row = (self.row + 1) % count;
                    }
                    InputEvent::Right | InputEvent::Char('l' | 'L') | InputEvent::Enter => {
                        self.adjust_current(1);
                    }
                    InputEvent::Left | InputEvent::Char('h' | 'H') | InputEvent::Backspace => {
                        self.adjust_current(-1);
                    }
                    InputEvent::Tab => {
                        self.tab = (self.tab + 1) % TABS.len();
                        self.row = 0;
                    }
                    InputEvent::BackTab => {
                        self.tab = (self.tab + TABS.len() - 1) % TABS.len();
                        self.row = 0;
                    }
                    InputEvent::Char('p' | 'P') => self.audition_burst(),
                    InputEvent::Char('t' | 'T') => self.toggle_daemon(),
                    InputEvent::Char('r' | 'R') => self.reset_current_tab(),
                    InputEvent::MouseWheel(dir) => {
                        if dir < 0 {
                            self.row = (self.row + count - 1) % count;
                        } else {
                            self.row = (self.row + 1) % count;
                        }
                    }
                    InputEvent::MouseClick { button, x, y } => {
                        if y == 3 {
                            for (i, &(start, end)) in self.tab_zones.iter().enumerate() {
                                if x >= start && x <= end {
                                    self.tab = i;
                                    self.row = 0;
                                    break;
                                }
                            }
                        } else if y >= 6 {
                            let idx = (y - 6) as usize;
                            if idx < count {
                                self.row = idx;
                                if x > ADJUST_COL_THRESHOLD {
                                    self.adjust_current(if button == 2 { -1 } else { 1 });
                                }
                            }
                        }
                    }
                    _ => {}
                }
            }
        }
        true
    }
}

fn fmt_bool(val: bool) -> String {
    if val {
        format!("{C_GREEN}ON{C_RESET}")
    } else {
        format!("{C_RED}OFF{C_RESET}")
    }
}

pub fn run_tui(config_path: &Path) -> Result<(), String> {
    Config::ensure_file_exists(config_path)?;
    let cfg = Config::load_or_default(config_path)?;
    let guard = TerminalGuard::enter()?;
    let mut state = TuiState::new(config_path, cfg);

    let mut pfds = [
        libc::pollfd {
            fd: libc::STDIN_FILENO,
            events: libc::POLLIN,
            revents: 0,
        },
        libc::pollfd {
            fd: guard.sig_fd,
            events: libc::POLLIN,
            revents: 0,
        },
    ];

    loop {
        state.draw();
        let rc = unsafe { libc::poll(pfds.as_mut_ptr(), 2, -1) };
        if rc < 0 {
            if io::Error::last_os_error().kind() == io::ErrorKind::Interrupted {
                continue;
            }
            break;
        }

        if (pfds[1].revents & libc::POLLIN) != 0 {
            let mut siginfo: libc::signalfd_siginfo = unsafe { std::mem::zeroed() };
            let mut quit = false;
            loop {
                let n = unsafe {
                    libc::read(
                        guard.sig_fd,
                        (&mut siginfo as *mut libc::signalfd_siginfo).cast(),
                        std::mem::size_of::<libc::signalfd_siginfo>(),
                    )
                };
                if n <= 0 {
                    break;
                }
                if matches!(siginfo.ssi_signo as libc::c_int, libc::SIGINT | libc::SIGTERM) {
                    quit = true;
                }
            }
            if quit {
                break;
            }
        }

        if (pfds[0].revents & libc::POLLIN) != 0 {
            let mut b = 0u8;
            let n = unsafe { libc::read(libc::STDIN_FILENO, (&mut b as *mut u8).cast(), 1) };
            if n <= 0 {
                break;
            }
            if let Some(ev) = parse_input_event(b)
                && !state.handle_event(ev)
            {
                break;
            }
        }
    }

    Ok(())
}
