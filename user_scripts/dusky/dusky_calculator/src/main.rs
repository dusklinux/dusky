//! Dusky Calculator: Native Rust calculator application for Arch Linux / Hyprland.
//!
//! Uses Iced 0.14 (Wayland xdg-toplevel + wgpu Vulkan/EGL), pure-Rust floating-point
//! and integer/bitwise engines, and dynamic Matugen theming (`dusky.json`).

#[path = "../../../rust_shared/ui_fonts.rs"]
mod fonts;

pub mod engine;
pub mod gpu;
pub mod icons;
pub mod renderer;
pub mod state;
pub mod theme;
pub mod ui;

use engine::CalcMode;
use iced_futures::futures::channel::mpsc::{self, UnboundedReceiver, UnboundedSender};
use std::env;
use std::fs::{self, OpenOptions};
use std::io::{BufRead, BufReader, Write};
use std::os::unix::fs::PermissionsExt;
use std::os::unix::net::{UnixListener, UnixStream};
use std::path::{Path, PathBuf};
use std::process::{Command, Stdio};
use std::sync::Mutex;
use std::time::Duration;
use ui::app::CalculatorApp;

pub const BASIC_DEFAULT_WIDTH: f32 = 380.0;
pub const BASIC_DEFAULT_HEIGHT: f32 = 560.0;
pub const WIDE_DEFAULT_WIDTH: f32 = 620.0;
pub const ADVANCED_DEFAULT_HEIGHT: f32 = 560.0;
pub const PROGRAMMER_DEFAULT_HEIGHT: f32 = 620.0;
pub const MIN_WIDTH: f32 = 340.0;
pub const MIN_HEIGHT: f32 = 480.0;

pub fn default_size_for_mode(mode: CalcMode) -> (f32, f32) {
    match mode {
        CalcMode::Basic => (BASIC_DEFAULT_WIDTH, BASIC_DEFAULT_HEIGHT),
        CalcMode::Advanced => (WIDE_DEFAULT_WIDTH, ADVANCED_DEFAULT_HEIGHT),
        CalcMode::Programmer => (WIDE_DEFAULT_WIDTH, PROGRAMMER_DEFAULT_HEIGHT),
    }
}

static IPC_RECEIVER: Mutex<Option<UnboundedReceiver<IpcCommand>>> = Mutex::new(None);

#[derive(Debug, Clone, PartialEq, Default)]
pub struct LaunchOptions {
    pub initial_mode: Option<CalcMode>,
    pub initial_expression: Option<String>,
    pub win_width: Option<f32>,
    pub win_height: Option<f32>,
    pub toggle: bool,
}

impl LaunchOptions {
    /// Resolves initial window geometry with precedence:
    /// explicit CLI override > saved prefs (when mode wasn't overridden) > mode default.
    pub fn resolved_window_size(
        &self,
        mode: CalcMode,
        saved: Option<(f32, f32)>,
        saved_mode: CalcMode,
    ) -> (f32, f32) {
        let (default_w, default_h) = default_size_for_mode(mode);
        let usable_saved = if self.initial_mode.is_some_and(|m| m != saved_mode) {
            None
        } else {
            saved
        };
        let width = self
            .win_width
            .or_else(|| usable_saved.map(|(w, _)| w))
            .unwrap_or(default_w)
            .max(MIN_WIDTH);
        let height = self
            .win_height
            .or_else(|| usable_saved.map(|(_, h)| h))
            .unwrap_or(default_h)
            .max(MIN_HEIGHT);
        (width, height)
    }
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub enum IpcCommand {
    Focus,
    Toggle,
    SetMode(CalcMode),
    SetExpression(String),
}

#[derive(Debug, PartialEq)]
enum CliAction {
    Help,
    Version,
    Run(LaunchOptions),
}

struct BackgroundExecutor(iced_futures::futures::executor::ThreadPool);

impl iced_futures::Executor for BackgroundExecutor {
    fn new() -> Result<Self, iced_futures::futures::io::Error> {
        iced_futures::futures::executor::ThreadPool::builder()
            .pool_size(2)
            .name_prefix("calc-worker")
            .create()
            .map(Self)
    }

    fn spawn(&self, future: impl std::future::Future<Output = ()> + Send + 'static) {
        self.0.spawn_ok(future);
    }

    fn block_on<T>(&self, future: impl std::future::Future<Output = T>) -> T {
        iced_futures::futures::executor::block_on(future)
    }
}

fn sanitize_expression(raw: &str) -> String {
    raw.replace(['\r', '\n', '\t'], " ").trim().to_string()
}

fn parse_args<I>(args: I) -> Result<CliAction, String>
where
    I: IntoIterator<Item = String>,
{
    let mut options = LaunchOptions::default();
    let mut expr_parts: Vec<String> = Vec::new();
    let mut args_iter = args.into_iter();
    let mut positional_only = false;

    while let Some(arg) = args_iter.next() {
        if positional_only {
            if !arg.trim().is_empty() {
                expr_parts.push(arg);
            }
            continue;
        }

        match arg.as_str() {
            "--" => {
                positional_only = true;
            }
            "--help" | "-h" => return Ok(CliAction::Help),
            "--version" | "-v" | "-V" => return Ok(CliAction::Version),
            "--toggle" => {
                options.toggle = true;
            }
            "--mode" | "-m" => {
                let raw = args_iter.next().ok_or_else(|| {
                    "Option --mode requires basic, advanced, or programmer".to_string()
                })?;
                options.initial_mode = Some(CalcMode::parse(&raw).ok_or_else(|| {
                    format!("Invalid --mode value '{raw}'; expected basic, advanced, or programmer")
                })?);
            }
            "--width" | "-w" => {
                let raw = args_iter
                    .next()
                    .ok_or_else(|| "Option --width requires a positive pixel value".to_string())?;
                let width = raw
                    .parse::<f32>()
                    .ok()
                    .filter(|v| v.is_finite() && *v > 0.0)
                    .ok_or_else(|| format!("Invalid --width value '{raw}'"))?;
                options.win_width = Some(width.max(MIN_WIDTH));
            }
            "--height" => {
                let raw = args_iter
                    .next()
                    .ok_or_else(|| "Option --height requires a positive pixel value".to_string())?;
                let height = raw
                    .parse::<f32>()
                    .ok()
                    .filter(|v| v.is_finite() && *v > 0.0)
                    .ok_or_else(|| format!("Invalid --height value '{raw}'"))?;
                options.win_height = Some(height.max(MIN_HEIGHT));
            }
            flag if flag.starts_with("--") => {
                return Err(format!("Unknown option: {flag}; use --help for usage"));
            }
            flag if flag.starts_with('-')
                && flag.len() > 1
                && !flag.as_bytes()[1].is_ascii_digit()
                && flag.as_bytes()[1] != b'.'
                && flag.as_bytes()[1] != b'(' =>
            {
                return Err(format!("Unknown option: {flag}; use --help for usage"));
            }
            positional => {
                if !positional.trim().is_empty() {
                    expr_parts.push(positional.to_string());
                }
            }
        }
    }

    if !expr_parts.is_empty() {
        let joined = sanitize_expression(&expr_parts.join(" "));
        if !joined.is_empty() {
            options.initial_expression = Some(joined);
        }
    }

    Ok(CliAction::Run(options))
}

fn print_help() {
    println!("Dusky Calculator (Rust)");
    println!("Usage: dusky_calculator [OPTIONS] [EXPRESSION ...]\n");
    println!("Options:");
    println!("  --version, -v           Show version and exit");
    println!("  --mode, -m <MODE>       Open in mode: basic, advanced, or programmer");
    println!("  --width, -w <PX>        Set initial window width (min 340)");
    println!("  --height <PX>           Set initial window height (min 480)");
    println!("  --toggle                Close an existing instance if running, otherwise launch");
    println!("  --help, -h              Show this help\n");
    println!("Behavior:");
    println!("  Native Wayland/Hyprland calculator with Basic, Scientific, and Programmer modes.");
    println!("  Re-launching focuses the running instance and forwards any mode or expression.");
}

pub fn runtime_dir() -> PathBuf {
    if let Some(dir) = env::var_os("XDG_RUNTIME_DIR")
        .filter(|v| !v.is_empty())
        .map(PathBuf::from)
        .filter(|p| p.is_absolute() && p.is_dir())
    {
        return dir;
    }

    let uid = unsafe { libc::geteuid() };
    let fallback = PathBuf::from(format!("/tmp/dusky-runtime-{uid}"));
    if !fallback.exists() {
        let _ = fs::create_dir_all(&fallback);
        let _ = fs::set_permissions(&fallback, fs::Permissions::from_mode(0o700));
    }
    fallback
}

fn instance_lock_path() -> PathBuf {
    runtime_dir().join("dusky_calculator.lock")
}

fn instance_socket_path() -> PathBuf {
    runtime_dir().join("dusky_calculator.sock")
}

struct SingleInstanceGuard {
    _lock: fs::File,
}

impl SingleInstanceGuard {
    fn acquire() -> Result<Option<Self>, String> {
        let path = instance_lock_path();
        let file = OpenOptions::new()
            .write(true)
            .create(true)
            .truncate(false)
            .open(&path)
            .map_err(|e| format!("Could not open {}: {e}", path.display()))?;
        match file.try_lock() {
            Ok(()) => Ok(Some(Self { _lock: file })),
            Err(fs::TryLockError::WouldBlock) => Ok(None),
            Err(e) => Err(format!("Could not lock {}: {e}", path.display())),
        }
    }
}

struct SocketGuard(PathBuf);

impl Drop for SocketGuard {
    fn drop(&mut self) {
        let _ = fs::remove_file(&self.0);
    }
}

pub fn focus_hyprland_window() {
    if env::var_os("HYPRLAND_INSTANCE_SIGNATURE").is_none() {
        return;
    }
    let mut cmd = Command::new("hyprctl");
    gpu::inherit_session_environment(&mut cmd);
    let _ = cmd
        .args(["dispatch", "focuswindow", "class:^dusky_calculator$"])
        .stdin(Stdio::null())
        .stdout(Stdio::null())
        .stderr(Stdio::null())
        .spawn();
}

fn format_ipc_payload(options: &LaunchOptions) -> String {
    let mut payload = String::new();
    if options.toggle {
        payload.push_str("toggle\n");
        return payload;
    }

    if let Some(mode) = options.initial_mode {
        payload.push_str(&format!("mode\t{}\n", mode.as_str()));
    }
    if let Some(expr) = &options.initial_expression {
        let clean = sanitize_expression(expr);
        if !clean.is_empty() {
            payload.push_str(&format!("expr\t{clean}\n"));
        }
    }
    payload.push_str("focus\n");
    payload
}

fn parse_ipc_line(line: &str) -> Option<IpcCommand> {
    let trimmed = line.trim_end_matches(['\r', '\n']);
    if trimmed.is_empty() {
        return None;
    }
    if trimmed == "focus" {
        return Some(IpcCommand::Focus);
    }
    if trimmed == "toggle" {
        return Some(IpcCommand::Toggle);
    }
    if let Some(rest) = trimmed.strip_prefix("mode\t") {
        return CalcMode::parse(rest).map(IpcCommand::SetMode);
    }
    if let Some(rest) = trimmed.strip_prefix("expr\t") {
        let clean = sanitize_expression(rest);
        if !clean.is_empty() {
            return Some(IpcCommand::SetExpression(clean));
        }
    }
    None
}

fn send_to_existing_instance(sock_path: &Path, options: &LaunchOptions) -> bool {
    let Ok(mut stream) = UnixStream::connect(sock_path) else {
        return false;
    };
    let _ = stream.set_write_timeout(Some(Duration::from_millis(150)));
    let payload = format_ipc_payload(options);
    if stream.write_all(payload.as_bytes()).is_err() {
        return false;
    }
    let _ = stream.flush();
    if !options.toggle {
        focus_hyprland_window();
    }
    true
}

fn spawn_ipc_listener(listener: UnixListener, sender: UnboundedSender<IpcCommand>) {
    let _ = std::thread::Builder::new()
        .name("calc-ipc".into())
        .spawn(move || {
            for incoming in listener.incoming() {
                let Ok(stream) = incoming else {
                    continue;
                };
                let _ = stream.set_read_timeout(Some(Duration::from_millis(250)));
                let mut reader = BufReader::new(stream);
                let mut line = String::new();
                let mut total_bytes = 0usize;
                while total_bytes < 8192 {
                    line.clear();
                    match reader.read_line(&mut line) {
                        Ok(0) => break,
                        Ok(n) => {
                            total_bytes += n;
                            if let Some(cmd) = parse_ipc_line(&line) {
                                if sender.unbounded_send(cmd).is_err() {
                                    return;
                                }
                            }
                        }
                        Err(_) => break,
                    }
                }
            }
        });
}

pub fn take_ipc_receiver() -> Option<UnboundedReceiver<IpcCommand>> {
    IPC_RECEIVER.lock().ok()?.take()
}

fn main() -> iced::Result {
    renderer::trace_startup();
    let options = match parse_args(env::args().skip(1)) {
        Ok(CliAction::Help) => {
            print_help();
            return Ok(());
        }
        Ok(CliAction::Version) => {
            println!("dusky_calculator {}", env!("CARGO_PKG_VERSION"));
            return Ok(());
        }
        Ok(CliAction::Run(options)) => options,
        Err(error) => {
            eprintln!("{error}");
            std::process::exit(2);
        }
    };

    let sock_path = instance_socket_path();
    if send_to_existing_instance(&sock_path, &options) {
        return Ok(());
    }

    let _guard = match SingleInstanceGuard::acquire() {
        Ok(Some(guard)) => guard,
        Ok(None) => {
            // Another instance just acquired the lock; wait briefly for its socket to bind.
            for _ in 0..5 {
                std::thread::sleep(Duration::from_millis(25));
                if send_to_existing_instance(&sock_path, &options) {
                    return Ok(());
                }
            }
            return Ok(());
        }
        Err(error) => {
            eprintln!("Could not start Dusky Calculator: {error}");
            std::process::exit(1);
        }
    };

    // Pin compositor GPU drivers strictly before spawning any IPC, worker, or Iced threads.
    gpu::optimize_environment();
    renderer::trace_phase("gpu-ready");

    let _ = fs::remove_file(&sock_path);
    let _socket_guard = match UnixListener::bind(&sock_path) {
        Ok(listener) => {
            let (tx, rx) = mpsc::unbounded();
            if let Ok(mut slot) = IPC_RECEIVER.lock() {
                *slot = Some(rx);
            }
            spawn_ipc_listener(listener, tx);
            Some(SocketGuard(sock_path))
        }
        Err(error) => {
            eprintln!("Warning: could not bind dusky_calculator IPC socket: {error}");
            None
        }
    };

    fonts::initialize();
    renderer::trace_phase("fonts-ready");

    let persisted = state::load();
    let active_mode = options.initial_mode.unwrap_or(persisted.mode);
    let (init_width, init_height) =
        options.resolved_window_size(active_mode, persisted.saved_window_size(), persisted.mode);

    let window_settings = iced::window::Settings {
        size: iced::Size::new(init_width, init_height),
        min_size: Some(iced::Size::new(MIN_WIDTH, MIN_HEIGHT)),
        resizable: true,
        decorations: false,
        platform_specific: iced_core::window::settings::PlatformSpecific {
            application_id: "dusky_calculator".into(),
            override_redirect: false,
        },
        exit_on_close_request: false,
        ..Default::default()
    };

    let launch = options.clone();
    iced::application(
        move || CalculatorApp::boot(launch.clone(), persisted.clone(), (init_width, init_height)),
        CalculatorApp::update,
        CalculatorApp::view,
    )
    .title("Dusky Calculator")
    .window(window_settings)
    .executor::<BackgroundExecutor>()
    .default_font(iced_core::Font::with_name(fonts::DEFAULT_FAMILY))
    .subscription(CalculatorApp::subscription)
    .theme(app_theme)
    .style(app_style)
    .run()
}

fn app_style(app: &CalculatorApp, _theme: &iced_core::Theme) -> iced_core::theme::Style {
    iced_core::theme::Style {
        background_color: app.theme.bg,
        text_color: app.theme.fg,
    }
}

fn app_theme(app: &CalculatorApp) -> iced_core::Theme {
    let palette = app.theme;
    iced_core::Theme::custom(
        "Matugen",
        iced_core::theme::Palette {
            background: palette.bg,
            text: palette.fg,
            primary: palette.accent,
            success: palette.success,
            warning: palette.tertiary,
            danger: palette.danger,
        },
    )
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn cli_parses_flags_modes_and_positional_expressions() {
        let parsed = parse_args([
            "--mode".into(),
            "programmer".into(),
            "-w".into(),
            "640".into(),
            "--height".into(),
            "620".into(),
            "0xFF".into(),
            "AND".into(),
            "0x0F".into(),
        ])
        .unwrap();

        assert_eq!(
            parsed,
            CliAction::Run(LaunchOptions {
                initial_mode: Some(CalcMode::Programmer),
                initial_expression: Some("0xFF AND 0x0F".into()),
                win_width: Some(640.0),
                win_height: Some(620.0),
                toggle: false,
            })
        );

        // Negative number expression works without tripping short-flag rejection.
        let neg = parse_args(["-2^2".into()]).unwrap();
        assert_eq!(
            neg,
            CliAction::Run(LaunchOptions {
                initial_expression: Some("-2^2".into()),
                ..Default::default()
            })
        );
    }

    #[test]
    fn cli_handles_help_version_toggle_and_rejects_invalid_args() {
        assert_eq!(parse_args(["--help".into()]).unwrap(), CliAction::Help);
        assert_eq!(parse_args(["-h".into()]).unwrap(), CliAction::Help);
        assert_eq!(
            parse_args(["--version".into()]).unwrap(),
            CliAction::Version
        );
        assert_eq!(parse_args(["-V".into()]).unwrap(), CliAction::Version);
        assert!(parse_args(["--mode".into(), "financial".into()]).is_err());
        assert!(parse_args(["--bogus".into()]).is_err());
        assert!(parse_args(["-x".into()]).is_err());
    }

    #[test]
    fn resolved_window_size_handles_mode_override_and_cli_priority() {
        let opts = LaunchOptions::default();
        assert_eq!(
            opts.resolved_window_size(CalcMode::Basic, None, CalcMode::Basic),
            (BASIC_DEFAULT_WIDTH, BASIC_DEFAULT_HEIGHT)
        );
        assert_eq!(
            opts.resolved_window_size(CalcMode::Basic, Some((420.0, 590.0)), CalcMode::Basic),
            (420.0, 590.0)
        );

        let override_mode = LaunchOptions {
            initial_mode: Some(CalcMode::Programmer),
            ..Default::default()
        };
        assert_eq!(
            override_mode.resolved_window_size(
                CalcMode::Programmer,
                Some((380.0, 560.0)),
                CalcMode::Basic,
            ),
            (WIDE_DEFAULT_WIDTH, PROGRAMMER_DEFAULT_HEIGHT)
        );
    }

    #[test]
    fn ipc_round_trips_commands() {
        let options = LaunchOptions {
            initial_mode: Some(CalcMode::Advanced),
            initial_expression: Some("sin(30) + 1".into()),
            ..Default::default()
        };
        let payload = format_ipc_payload(&options);
        let cmds: Vec<IpcCommand> = payload.lines().filter_map(parse_ipc_line).collect();
        assert_eq!(
            cmds,
            vec![
                IpcCommand::SetMode(CalcMode::Advanced),
                IpcCommand::SetExpression("sin(30) + 1".into()),
                IpcCommand::Focus,
            ]
        );

        let toggle_payload = format_ipc_payload(&LaunchOptions {
            toggle: true,
            ..Default::default()
        });
        assert_eq!(
            parse_ipc_line(toggle_payload.trim()),
            Some(IpcCommand::Toggle)
        );
    }
}
