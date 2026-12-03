use std::io::{self, Write};
use std::os::fd::RawFd;
use std::path::Path;
use std::thread;
use std::time::Duration;

use crate::audio::{AudioEngine, PackLoadStatus, ensure_pipewire_available};
use crate::config::{Config, DEFAULT_SOUNDPACK};
use crate::dsp::{AudioMode, KeyAction, KeyClass};
use crate::sample_pack::{discover_soundpacks_with_fallback, pack_has_config};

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
const MOUSE_ON: &str = "\x1b[?1000h\x1b[?1006h";
const MOUSE_OFF: &str = "\x1b[?1000l\x1b[?1006l";

const TABS: [&str; 4] = ["Audio", "Synthesis", "Devices", "Advanced"];
const SAMPLE_RATES: [u32; 4] = [0, 44_100, 48_000, 96_000];
const BUFFER_SIZES: [u32; 4] = [64, 128, 256, 512];
const MAX_VOICE_OPTS: [usize; 4] = [8, 16, 24, 32];
const IDLE_SUSPEND_OPTS: [u32; 7] = [0, 250, 500, 1_000, 3_000, 5_000, 10_000];

const ITEM_PADDING: usize = 28;

#[derive(Clone, Copy, PartialEq, Eq)]
enum ViewMode {
    Main,
    Keywords,
    AddKeyword,
}

#[derive(Clone, Copy, PartialEq, Eq)]
enum AuditionKind {
    None,
    AlphaPress,
    KeyReleasePair,
    SpacePress,
    MousePress,
}

#[derive(Clone, Copy)]
enum FieldId {
    AudioMode,
    Soundpack,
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
    SoundpackDirInfo,
    StateFileInfo,
}

struct ItemDef {
    label: &'static str,
    field: FieldId,
}

const TAB_ITEMS: [&[ItemDef]; 4] = [
    &[
        ItemDef { label: "Audio Mode", field: FieldId::AudioMode },
        ItemDef { label: "Soundpack", field: FieldId::Soundpack },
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
        ItemDef { label: "Soundpack Directory", field: FieldId::SoundpackDirInfo },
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
        raw.c_iflag &= !libc::IXON;
        raw.c_lflag &= !(libc::ICANON | libc::ECHO | libc::ISIG | libc::IEXTEN);
        raw.c_cc[libc::VMIN] = 1;
        raw.c_cc[libc::VTIME] = 0;

        if unsafe { libc::tcsetattr(libc::STDIN_FILENO, libc::TCSAFLUSH, &raw) } != 0 {
            return Err(format!("tcsetattr failed: {}", io::Error::last_os_error()));
        }

        // Handle SIGWINCH, SIGINT, SIGTERM, and SIGHUP (e.g. closing floating terminal) cleanly.
        let mut mask: libc::sigset_t = unsafe { std::mem::zeroed() };
        unsafe {
            libc::sigemptyset(&mut mask);
            libc::sigaddset(&mut mask, libc::SIGWINCH);
            libc::sigaddset(&mut mask, libc::SIGINT);
            libc::sigaddset(&mut mask, libc::SIGTERM);
            libc::sigaddset(&mut mask, libc::SIGHUP);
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

fn truncate_chars(text: &str, max_chars: usize) -> String {
    if max_chars == 0 {
        return String::new();
    }
    let count = text.chars().count();
    if count <= max_chars {
        return text.to_owned();
    }
    if max_chars == 1 {
        return "…".to_owned();
    }
    let mut out: String = text.chars().take(max_chars - 1).collect();
    out.push('…');
    out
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

fn cycle_string_slice(opts: &[String], current: &str, dir: i32) -> String {
    let len = opts.len() as i32;
    if len == 0 {
        return current.to_owned();
    }
    let idx = opts.iter().position(|v| v == current).map(|i| i as i32);
    let next = match idx {
        Some(i) => ((i + dir) % len + len) % len,
        None => if dir >= 0 { 0 } else { len - 1 },
    };
    opts[next as usize].clone()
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
    available_packs: Vec<String>,
    selected_pack_installed: bool,
    tab: usize,
    row: usize,
    kw_row: usize,
    view: ViewMode,
    input_buf: String,
    status_msg: String,
    daemon_running: bool,
    preview_audio: Option<AudioEngine>,
    tab_zones: Vec<(u16, u16)>,
    adjust_col_threshold: u16,
}

impl<'a> TuiState<'a> {
    fn new(config_path: &'a Path, cfg: Config) -> Self {
        let daemon_running = crate::daemon_is_running();
        let mut state = Self {
            config_path,
            cfg,
            available_packs: Vec::new(),
            selected_pack_installed: false,
            tab: 0,
            row: 0,
            kw_row: 0,
            view: ViewMode::Main,
            input_buf: String::new(),
            status_msg: String::from("Ready"),
            daemon_running,
            preview_audio: None,
            tab_zones: Vec::new(),
            adjust_col_threshold: (ITEM_PADDING + 5) as u16,
        };
        state.refresh_soundpacks();
        state
    }

    fn refresh_soundpacks(&mut self) {
        if let Ok(base_dir) = self.cfg.effective_soundpack_dir() {
            self.available_packs = discover_soundpacks_with_fallback(
                &base_dir,
                &[DEFAULT_SOUNDPACK, &self.cfg.audio.soundpack],
            );
            self.selected_pack_installed =
                pack_has_config(&base_dir.join(&self.cfg.audio.soundpack));
        } else {
            self.available_packs = vec![DEFAULT_SOUNDPACK.to_owned()];
            if self.cfg.audio.soundpack != DEFAULT_SOUNDPACK {
                self.available_packs.push(self.cfg.audio.soundpack.clone());
            }
            self.selected_pack_installed = false;
        }
    }

    /// Returns true if the daemon running status changed.
    fn refresh_daemon_state(&mut self) -> bool {
        if let Some(audio) = self.preview_audio.as_ref() {
            audio.reclaim_retired();
        }
        let now_running = crate::daemon_is_running();
        let changed = now_running != self.daemon_running;
        self.daemon_running = now_running;
        if self.daemon_running && self.preview_audio.is_some() {
            // Never hold a second PipeWire stream while daemon is active (avoids double clicks).
            self.preview_audio = None;
        }
        changed
    }

    fn persist_and_sync(&mut self, format_changed: bool, pack_changed: bool, audition: AuditionKind) {
        self.cfg.sanitize();
        if pack_changed {
            self.refresh_soundpacks();
        }
        if let Err(err) = self.cfg.save_atomic(self.config_path) {
            self.status_msg = format!("Save failed: {err}");
            return;
        }

        self.refresh_daemon_state();
        if self.daemon_running {
            match crate::reload_daemon_quiet() {
                Ok(true) => {
                    if self.cfg.audio_mode() == AudioMode::Soundpack && !self.selected_pack_installed
                    {
                        self.status_msg = format!(
                            "Saved & reloaded (pack '{}' missing; procedural fallback)",
                            self.cfg.audio.soundpack
                        );
                    } else {
                        self.status_msg = "Saved & live-reloaded running daemon".to_owned();
                    }
                }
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

        if audition == AuditionKind::None {
            if let Some(audio) = self.preview_audio.as_mut() {
                let _ = audio.apply_config(&self.cfg, pack_changed);
            }
            return;
        }

        let created = self.ensure_preview_audio();
        let Some(audio) = self.preview_audio.as_mut() else {
            return;
        };
        if !created {
            let _ = audio.apply_config(&self.cfg, pack_changed);
        }

        let soundpack_active = audio.is_soundpack_active();
        if let PackLoadStatus::FallbackToProcedural { pack_name, .. } = audio.pack_status() {
            self.status_msg = format!(
                "Saved (pack '{pack_name}' unavailable; previewing '{}')",
                self.cfg.audio.preset
            );
        }

        match audition {
            AuditionKind::None => {}
            AuditionKind::AlphaPress => {
                audio.trigger_preview(30, KeyClass::Alpha, KeyAction::Press);
            }
            AuditionKind::KeyReleasePair => {
                audio.trigger_preview(30, KeyClass::Alpha, KeyAction::Press);
                if soundpack_active {
                    self.status_msg =
                        "Saved (key-up release applies in procedural mode/fallback)".to_owned();
                } else if self.cfg.synthesis.enable_key_release {
                    thread::sleep(Duration::from_millis(32));
                    audio.trigger_preview(30, KeyClass::Alpha, KeyAction::Release);
                } else {
                    self.status_msg =
                        "Saved (enable Key-Up Release to audition release scale)".to_owned();
                }
            }
            AuditionKind::SpacePress => {
                audio.trigger_preview(57, KeyClass::Space, KeyAction::Press);
            }
            AuditionKind::MousePress => {
                audio.trigger_preview(0x110, KeyClass::Mouse, KeyAction::Press);
            }
        }
    }

    /// Returns `true` if a brand-new `AudioEngine` was just created.
    fn ensure_preview_audio(&mut self) -> bool {
        if self.daemon_running || self.preview_audio.is_some() {
            return false;
        }
        ensure_pipewire_available();
        match AudioEngine::new("Dusky Click Preview", &self.cfg) {
            Ok(engine) => {
                self.preview_audio = Some(engine);
                true
            }
            Err(err) => {
                self.status_msg = format!("Preview unavailable: {err}");
                false
            }
        }
    }

    fn audition_burst(&mut self) {
        self.refresh_daemon_state();
        if self.daemon_running {
            self.status_msg = "Daemon is running — type anywhere to hear live changes!".to_owned();
            return;
        }
        let created = self.ensure_preview_audio();
        let Some(audio) = self.preview_audio.as_mut() else {
            return;
        };
        if !created {
            let _ = audio.apply_config(&self.cfg, true);
        }
        let soundpack_active = audio.is_soundpack_active();
        let release = !soundpack_active && self.cfg.synthesis.enable_key_release;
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
        self.status_msg = match audio.pack_status() {
            PackLoadStatus::Loaded {
                pack_name,
                unique_clips,
                ..
            } => format!("Previewed soundpack '{pack_name}' ({unique_clips} clips)"),
            PackLoadStatus::FallbackToProcedural { pack_name, .. } => format!(
                "Pack '{pack_name}' missing — previewed procedural '{}'",
                self.cfg.audio.preset
            ),
            PackLoadStatus::ProceduralMode => {
                format!("Previewed procedural preset '{}'", self.cfg.audio.preset)
            }
        };
    }

    fn adjust_current(&mut self, dir: i32) {
        let items = TAB_ITEMS[self.tab];
        if self.row >= items.len() {
            return;
        }
        let field = items[self.row].field;
        let mut format_changed = false;
        let mut pack_changed = false;
        let mut audition = AuditionKind::None;

        match field {
            FieldId::AudioMode => {
                let next = self.cfg.audio_mode().cycle(dir);
                self.cfg.audio.mode = next.as_str().to_owned();
                pack_changed = true;
                audition = AuditionKind::AlphaPress;
            }
            FieldId::Soundpack => {
                self.refresh_soundpacks();
                let next = cycle_string_slice(&self.available_packs, &self.cfg.audio.soundpack, dir);
                self.cfg.audio.soundpack = next;
                pack_changed = true;
                audition = AuditionKind::AlphaPress;
            }
            FieldId::Preset => {
                let next = self.cfg.preset_id().cycle(dir);
                self.cfg.audio.preset = next.as_str().to_owned();
                audition = AuditionKind::AlphaPress;
            }
            FieldId::Volume => {
                self.cfg.audio.volume = step_f32(self.cfg.audio.volume, dir, 0.05, 0.05, 1.50);
                audition = AuditionKind::AlphaPress;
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
                audition = AuditionKind::AlphaPress;
            }
            FieldId::IdleSuspend => {
                self.cfg.audio.idle_suspend_ms =
                    cycle_slice(&IDLE_SUSPEND_OPTS, self.cfg.audio.idle_suspend_ms, dir);
            }
            FieldId::EnableKeyRelease => {
                self.cfg.synthesis.enable_key_release = !self.cfg.synthesis.enable_key_release;
                audition = if self.cfg.synthesis.enable_key_release {
                    AuditionKind::KeyReleasePair
                } else {
                    AuditionKind::AlphaPress
                };
            }
            FieldId::ReleaseVolume => {
                self.cfg.synthesis.release_volume =
                    step_f32(self.cfg.synthesis.release_volume, dir, 0.05, 0.10, 0.80);
                audition = AuditionKind::KeyReleasePair;
            }
            FieldId::Randomization => {
                self.cfg.synthesis.randomization =
                    step_f32(self.cfg.synthesis.randomization, dir, 0.05, 0.0, 1.0);
                audition = AuditionKind::AlphaPress;
            }
            FieldId::StabilizerDepth => {
                self.cfg.synthesis.stabilizer_depth =
                    step_f32(self.cfg.synthesis.stabilizer_depth, dir, 0.05, 0.50, 1.50);
                audition = AuditionKind::SpacePress;
            }
            FieldId::EnableTrackpads => {
                self.cfg.devices.enable_trackpad_sounds = !self.cfg.devices.enable_trackpad_sounds;
            }
            FieldId::AutoDetectTouchpads => {
                self.cfg.devices.auto_detect_touchpads = !self.cfg.devices.auto_detect_touchpads;
            }
            FieldId::EnableMouse => {
                self.cfg.devices.enable_mouse_sounds = !self.cfg.devices.enable_mouse_sounds;
                if self.cfg.devices.enable_mouse_sounds {
                    audition = AuditionKind::MousePress;
                }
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
            FieldId::SoundpackDirInfo => {
                self.status_msg =
                    "Edit audio.soundpack_dir in config.toml to override default pack directory"
                        .to_owned();
                return;
            }
            FieldId::StateFileInfo => {
                self.status_msg =
                    "Edit general.state_file in config.toml to override default path".to_owned();
                return;
            }
        }

        self.persist_and_sync(format_changed, pack_changed, audition);
    }

    fn reset_current_tab(&mut self) {
        let def = Config::default();
        let mut format_changed = false;
        let mut pack_changed = false;
        match self.tab {
            0 => {
                format_changed = self.cfg.stream_format_changed(&def);
                pack_changed = self.cfg.soundpack_config_changed(&def);
                self.cfg.audio = def.audio;
                self.refresh_soundpacks();
            }
            1 => self.cfg.synthesis = def.synthesis,
            2 => self.cfg.devices = def.devices,
            3 => self.cfg.general = def.general,
            _ => {}
        }
        self.persist_and_sync(format_changed, pack_changed, AuditionKind::None);
        self.status_msg = format!("Reset '{}' tab to defaults", TABS[self.tab]);
    }

    fn toggle_daemon(&mut self) {
        // Drop preview audio first so PipeWire doesn't briefly hold two streams.
        self.preview_audio = None;
        match crate::toggle_daemon_quiet(self.config_path) {
            Ok(started) => {
                self.daemon_running = started;
                self.status_msg = if started {
                    match self.cfg.audio_mode() {
                        AudioMode::Soundpack => {
                            if crate::configured_pack_available(&self.cfg) {
                                format!("Daemon started (pack: {})", self.cfg.audio.soundpack)
                            } else {
                                format!(
                                    "Daemon started (fallback: {})",
                                    self.cfg.audio.preset
                                )
                            }
                        }
                        AudioMode::Procedural => {
                            format!("Daemon started (preset: {})", self.cfg.audio.preset)
                        }
                    }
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

    fn format_field_value(&self, field: FieldId, max_w: usize) -> String {
        match field {
            FieldId::AudioMode => {
                let mode = self.cfg.audio_mode();
                let name = mode.as_str();
                let color = if mode == AudioMode::Soundpack {
                    C_GREEN
                } else {
                    C_CYAN
                };
                if max_w <= name.len() + 4 {
                    format!("{color}{}{C_RESET}", truncate_chars(name, max_w))
                } else {
                    let desc_budget = max_w.saturating_sub(name.len() + 3);
                    let desc = truncate_chars(mode.description(), desc_budget);
                    format!("{color}{name}{C_RESET} {C_GREY}({desc}){C_RESET}")
                }
            }
            FieldId::Soundpack => {
                let name = &self.cfg.audio.soundpack;
                let count = self.available_packs.len();
                let in_pack_mode = self.cfg.audio_mode() == AudioMode::Soundpack;
                let suffix = if !self.selected_pack_installed {
                    if in_pack_mode {
                        "missing -> procedural fallback".to_owned()
                    } else {
                        "missing on disk".to_owned()
                    }
                } else if in_pack_mode {
                    format!("{count} available")
                } else {
                    format!("inactive; {count} available")
                };

                let name_color = if !in_pack_mode {
                    C_GREY
                } else if self.selected_pack_installed {
                    C_WHITE
                } else {
                    C_YELLOW
                };

                if max_w <= name.len() + 4 {
                    format!("{name_color}{}{C_RESET}", truncate_chars(name, max_w))
                } else {
                    let desc_budget = max_w.saturating_sub(name.len() + 3);
                    let desc = truncate_chars(&suffix, desc_budget);
                    let suffix_color = if !self.selected_pack_installed && in_pack_mode {
                        C_YELLOW
                    } else {
                        C_GREY
                    };
                    format!("{name_color}{name}{C_RESET} {suffix_color}({desc}){C_RESET}")
                }
            }
            FieldId::Preset => {
                let p = self.cfg.preset_id();
                let name = p.as_str();
                let desc_full = if self.cfg.audio_mode() == AudioMode::Soundpack {
                    format!("fallback: {}", p.description())
                } else {
                    p.description().to_owned()
                };
                if max_w <= name.len() + 4 {
                    format!("{C_WHITE}{}{C_RESET}", truncate_chars(name, max_w))
                } else {
                    let desc_budget = max_w.saturating_sub(name.len() + 3);
                    let desc = truncate_chars(&desc_full, desc_budget);
                    format!("{C_WHITE}{name}{C_RESET} {C_GREY}({desc}){C_RESET}")
                }
            }
            FieldId::Volume => format!("{C_WHITE}{:.0}%{C_RESET}", self.cfg.audio.volume * 100.0),
            FieldId::SampleRate => {
                if self.cfg.audio.sample_rate == 0 {
                    let label = truncate_chars("Auto (match PipeWire)", max_w);
                    format!("{C_GREEN}{label}{C_RESET}")
                } else {
                    format!("{C_WHITE}{} Hz{C_RESET}", self.cfg.audio.sample_rate)
                }
            }
            FieldId::BufferSize => {
                let ref_rate = if self.cfg.audio.sample_rate > 0 {
                    self.cfg.audio.sample_rate
                } else {
                    48_000
                };
                let ms = self.cfg.audio.buffer_size as f32 / ref_rate as f32 * 1000.0;
                let suffix = if self.cfg.audio.sample_rate == 0 {
                    format!("(~{ms:.1} ms @ 48k)")
                } else {
                    format!("(~{ms:.1} ms)")
                };
                let num = self.cfg.audio.buffer_size.to_string();
                if max_w <= num.len() + 2 {
                    format!("{C_WHITE}{num}{C_RESET}")
                } else {
                    let sub = truncate_chars(&suffix, max_w.saturating_sub(num.len() + 1));
                    format!("{C_WHITE}{num}{C_RESET} {C_GREY}{sub}{C_RESET}")
                }
            }
            FieldId::MaxVoices => format!("{C_WHITE}{}{C_RESET}", self.cfg.audio.max_voices),
            FieldId::StereoWidth => {
                let pct = format!("{:.0}%", self.cfg.audio.stereo_width * 100.0);
                if self.cfg.audio.stereo_width <= 1e-4 && max_w > pct.len() + 10 {
                    let note = truncate_chars("(native stereo)", max_w.saturating_sub(pct.len() + 1));
                    format!("{C_WHITE}{pct}{C_RESET} {C_GREY}{note}{C_RESET}")
                } else {
                    format!("{C_WHITE}{pct}{C_RESET}")
                }
            }
            FieldId::IdleSuspend => {
                if self.cfg.audio.idle_suspend_ms == 0 {
                    let label = truncate_chars("OFF (always warm)", max_w);
                    format!("{C_GREEN}{label}{C_RESET}")
                } else {
                    format!("{C_WHITE}{} ms{C_RESET}", self.cfg.audio.idle_suspend_ms)
                }
            }
            FieldId::EnableKeyRelease => {
                let base = fmt_bool(self.cfg.synthesis.enable_key_release);
                if self.cfg.audio_mode() == AudioMode::Soundpack
                    && self.selected_pack_installed
                    && max_w > 18
                {
                    let note = truncate_chars("(procedural only)", max_w.saturating_sub(4));
                    format!("{base} {C_GREY}{note}{C_RESET}")
                } else {
                    base
                }
            }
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
            FieldId::ExcludedKeywordsMenu => {
                let text = format!(
                    "[+] Edit ({} entries)...",
                    self.cfg.devices.excluded_keywords.len()
                );
                format!("{C_YELLOW}{}{C_RESET}", truncate_chars(&text, max_w))
            }
            FieldId::Notifications => fmt_bool(self.cfg.general.notifications),
            FieldId::DebugMode => fmt_bool(self.cfg.general.debug),
            FieldId::SoundpackDirInfo => {
                let path = self
                    .cfg
                    .effective_soundpack_dir()
                    .map(|p| p.display().to_string())
                    .unwrap_or_else(|_| "<unresolved>".to_owned());
                format!("{C_GREY}{}{C_RESET}", truncate_chars(&path, max_w))
            }
            FieldId::StateFileInfo => {
                let path = self
                    .cfg
                    .effective_state_path()
                    .map(|p| p.display().to_string())
                    .unwrap_or_else(|_| "<unresolved>".to_owned());
                format!("{C_GREY}{}{C_RESET}", truncate_chars(&path, max_w))
            }
        }
    }

    fn draw(&mut self) {
        let (cols, rows) = terminal_size();
        let inner_w = cols.saturating_sub(2).min(84);
        let h_line = "─".repeat(inner_w);
        let label_w = cols.saturating_sub(18).clamp(12, ITEM_PADDING);
        self.adjust_col_threshold = (label_w + 5) as u16;
        let val_max_w = cols.saturating_sub(label_w + 7).max(6);

        let mut buf = String::with_capacity(4096);

        buf.push_str(CURSOR_HOME);
        buf.push_str(&format!("{C_MAGENTA}┌{h_line}┐{C_RESET}{CLR_EOL}\n"));

        let title_raw = format!("Dusky Click Configurator v{}", env!("CARGO_PKG_VERSION"));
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
        let max_title = inner_w.saturating_sub(status_plain.len() + 2);
        let title = truncate_chars(&title_raw, max_title);
        let header_vis = title.chars().count() + 2 + status_plain.len();
        let lpad = inner_w.saturating_sub(header_vis) / 2;
        let rpad = inner_w.saturating_sub(header_vis + lpad);
        buf.push_str(&format!(
            "{C_MAGENTA}│{}{C_WHITE}{title}{C_RESET}  {status_ansi}{}{C_MAGENTA}│{C_RESET}{CLR_EOL}\n",
            " ".repeat(lpad),
            " ".repeat(rpad)
        ));

        let body_slot_target = rows.saturating_sub(10).clamp(1, 9);

        match self.view {
            ViewMode::Main => {
                self.tab_zones.clear();
                let mut tab_line = format!("{C_MAGENTA}│ ");
                let mut col: u16 = 3;
                let mut used = 1usize;

                for (i, name) in TABS.iter().enumerate() {
                    let chunk_len = name.len() + 4;
                    if used + chunk_len > inner_w {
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
                    let label = truncate_chars(item.label, label_w);
                    let val = self.format_field_value(item.field, val_max_w);
                    if idx == self.row {
                        buf.push_str(&format!(
                            " {C_CYAN}➤ {C_INVERSE}{label:<label_w$}{C_RESET} : {val}{CLR_EOL}\n"
                        ));
                    } else {
                        buf.push_str(&format!("   {label:<label_w$} : {val}{CLR_EOL}\n"));
                    }
                }
                for _ in items.len()..body_slot_target {
                    buf.push_str(&format!("{CLR_EOL}\n"));
                }

                let footer = truncate_chars(
                    " [Tab] Category  [←/→ h/l] Adjust  [p] Preview  [t] Toggle Daemon  [r] Reset  [q] Quit",
                    cols,
                );
                buf.push_str(&format!("\n{C_CYAN}{footer}{C_RESET}{CLR_EOL}\n"));
            }

            ViewMode::Keywords | ViewMode::AddKeyword => {
                let crumb = truncate_chars(" « Back to Devices  (Excluded Keywords)", inner_w);
                let pad = inner_w.saturating_sub(crumb.chars().count());
                buf.push_str(&format!(
                    "{C_MAGENTA}│{C_CYAN}{crumb}{C_RESET}{}{C_MAGENTA}│{C_RESET}{CLR_EOL}\n",
                    " ".repeat(pad)
                ));
                buf.push_str(&format!("{C_MAGENTA}└{h_line}┘{C_RESET}{CLR_EOL}\n\n"));

                let kw_w = cols.saturating_sub(8).clamp(8, 32);
                if self.cfg.devices.excluded_keywords.is_empty() {
                    buf.push_str(&format!("   {C_GREY}(no excluded keywords){C_RESET}{CLR_EOL}\n"));
                } else {
                    for (idx, kw) in self.cfg.devices.excluded_keywords.iter().enumerate() {
                        let shown = truncate_chars(kw, kw_w);
                        if idx == self.kw_row && self.view == ViewMode::Keywords {
                            buf.push_str(&format!(
                                " {C_CYAN}➤ {C_INVERSE} {shown:<kw_w$} {C_RESET}{CLR_EOL}\n"
                            ));
                        } else {
                            buf.push_str(&format!("    {C_WHITE}{shown}{C_RESET}{CLR_EOL}\n"));
                        }
                    }
                }

                if self.view == ViewMode::AddKeyword {
                    let input_shown =
                        truncate_chars(&self.input_buf, cols.saturating_sub(16).max(8));
                    buf.push_str(&format!(
                        "\n {C_YELLOW}Add keyword:{C_RESET} {C_WHITE}{input_shown}{C_CYAN}_{C_RESET}{CLR_EOL}\n"
                    ));
                } else {
                    buf.push_str(&format!("\n{CLR_EOL}\n"));
                }

                let kw_target = body_slot_target.saturating_sub(2);
                for _ in self.cfg.devices.excluded_keywords.len()..kw_target {
                    buf.push_str(&format!("{CLR_EOL}\n"));
                }

                let footer_raw = if self.view == ViewMode::AddKeyword {
                    " [Enter] Confirm  [Backspace] Erase  [Esc] Cancel"
                } else {
                    " [a] Add Keyword  [d/Del] Remove Selected  [Esc/←] Back  [q] Quit"
                };
                let footer = truncate_chars(footer_raw, cols);
                buf.push_str(&format!("\n{C_CYAN}{footer}{C_RESET}{CLR_EOL}\n"));
            }
        }

        let status_shown = truncate_chars(&self.status_msg, cols.saturating_sub(9).max(8));
        buf.push_str(&format!(
            "{C_GREY} Status: {C_WHITE}{status_shown}{C_RESET}{CLR_EOL}\n"
        ));
        let cfg_str = self.config_path.display().to_string();
        let cfg_shown = truncate_chars(&cfg_str, cols.saturating_sub(9).max(8));
        buf.push_str(&format!(
            "{C_GREY} Config: {C_WHITE}{cfg_shown}{C_RESET}{CLR_EOL}{CLR_EOS}"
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
                        self.persist_and_sync(false, false, AuditionKind::None);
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
                        self.persist_and_sync(false, false, AuditionKind::None);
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
                        if self.tab == 0 {
                            self.refresh_soundpacks();
                        }
                    }
                    InputEvent::BackTab => {
                        self.tab = (self.tab + TABS.len() - 1) % TABS.len();
                        self.row = 0;
                        if self.tab == 0 {
                            self.refresh_soundpacks();
                        }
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
                                    if self.tab == 0 {
                                        self.refresh_soundpacks();
                                    }
                                    break;
                                }
                            }
                        } else if y >= 6 {
                            let idx = (y - 6) as usize;
                            if idx < count {
                                self.row = idx;
                                if x > self.adjust_col_threshold {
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

    let mut needs_redraw = true;

    loop {
        if needs_redraw {
            state.draw();
            needs_redraw = false;
        }

        // 1 s timeout keeps [RUNNING]/[STOPPED] fresh, reclaims retired banks, and drops preview if toggled externally.
        let rc = unsafe { libc::poll(pfds.as_mut_ptr(), 2, 1000) };
        if rc < 0 {
            if io::Error::last_os_error().kind() == io::ErrorKind::Interrupted {
                continue;
            }
            break;
        }
        if rc == 0 {
            if state.refresh_daemon_state() {
                needs_redraw = true;
            }
            continue;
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
                match siginfo.ssi_signo as libc::c_int {
                    libc::SIGINT | libc::SIGTERM | libc::SIGHUP => quit = true,
                    libc::SIGWINCH => needs_redraw = true,
                    _ => {}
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
            if let Some(ev) = parse_input_event(b) {
                if !state.handle_event(ev) {
                    break;
                }
                needs_redraw = true;
            }
        } else if (pfds[0].revents & (libc::POLLHUP | libc::POLLERR | libc::POLLNVAL)) != 0 {
            break;
        }
    }

    Ok(())
}
