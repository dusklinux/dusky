//! Dusky Clock: Native Rust clocks application for Arch Linux / Hyprland.
//!
//! Uses Iced 0.14 (Wayland xdg-toplevel + wgpu Vulkan/EGL), offline IANA
//! world clocks (`chrono-tz`), recurring/one-shot alarms, monotonic stopwatch,
//! concurrent countdown timers, atomic JSON persistence, on-demand systemd
//! background daemon, and dynamic Matugen theming.

#[path = "../../../rust_shared/ui_fonts.rs"]
mod fonts;

pub mod gpu;
pub mod icons;
pub mod model;
pub mod renderer;
pub mod service;
pub mod storage;
pub mod theme;
pub mod ui;

use iced_futures::futures::channel::mpsc::{self, UnboundedReceiver, UnboundedSender};
use model::ClockTab;
use std::env;
use std::fs::{self, OpenOptions};
use std::io::{BufRead, BufReader, Write};
use std::os::unix::fs::PermissionsExt;
use std::os::unix::net::{UnixListener, UnixStream};
use std::path::{Path, PathBuf};
use std::process::{Command, Stdio};
use std::sync::Mutex;
use std::time::Duration;
use ui::app::ClockApp;

pub const DEFAULT_WIDTH: f32 = 760.0;
pub const DEFAULT_HEIGHT: f32 = 560.0;
pub const MIN_WIDTH: f32 = 420.0;
pub const MIN_HEIGHT: f32 = 500.0;

static IPC_RECEIVER: Mutex<Option<UnboundedReceiver<IpcCommand>>> = Mutex::new(None);

#[derive(Debug, Clone, PartialEq, Default)]
pub struct LaunchOptions {
    pub initial_tab: Option<ClockTab>,
    pub win_width: Option<f32>,
    pub win_height: Option<f32>,
    pub data_dir: Option<PathBuf>,
    pub toggle: bool,
}

impl LaunchOptions {
    /// Resolves initial window geometry with precedence: explicit CLI override > saved prefs > default.
    pub fn resolved_window_size(&self, saved: Option<(f32, f32)>) -> (f32, f32) {
        let width = self
            .win_width
            .or_else(|| saved.map(|(w, _)| w))
            .unwrap_or(DEFAULT_WIDTH)
            .max(MIN_WIDTH);
        let height = self
            .win_height
            .or_else(|| saved.map(|(_, h)| h))
            .unwrap_or(DEFAULT_HEIGHT)
            .max(MIN_HEIGHT);
        (width, height)
    }
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum IpcCommand {
    Focus,
    Toggle,
    SelectTab(ClockTab),
}

#[derive(Debug, PartialEq)]
enum CliAction {
    Help,
    Version,
    Daemon { data_dir: Option<PathBuf> },
    Run(LaunchOptions),
}

struct BackgroundExecutor(iced_futures::futures::executor::ThreadPool);

impl iced_futures::Executor for BackgroundExecutor {
    fn new() -> Result<Self, iced_futures::futures::io::Error> {
        iced_futures::futures::executor::ThreadPool::builder()
            .pool_size(2)
            .name_prefix("clock-worker")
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

fn resolve_cli_path(raw: &str, cwd: &Path) -> PathBuf {
    let expanded = if let Some(rest) = raw.strip_prefix("~/") {
        if let Some(home) = env::var_os("HOME").filter(|h| !h.is_empty()) {
            PathBuf::from(home).join(rest)
        } else {
            PathBuf::from(raw)
        }
    } else {
        PathBuf::from(raw)
    };

    if expanded.is_absolute() {
        expanded
    } else {
        cwd.join(expanded)
    }
}

fn parse_args<I>(args: I, cwd: &Path) -> Result<CliAction, String>
where
    I: IntoIterator<Item = String>,
{
    let mut options = LaunchOptions::default();
    let mut daemon_mode = false;
    let mut args_iter = args.into_iter();

    while let Some(arg) = args_iter.next() {
        match arg.as_str() {
            "--help" | "-h" => return Ok(CliAction::Help),
            "--version" | "-v" | "-V" => return Ok(CliAction::Version),
            "--daemon" => {
                daemon_mode = true;
            }
            "--toggle" => {
                options.toggle = true;
            }
            "--tab" | "--view" => {
                let raw = args_iter.next().ok_or_else(|| {
                    format!("Option {arg} requires world, alarms, stopwatch, or timers")
                })?;
                options.initial_tab = Some(ClockTab::parse(&raw).ok_or_else(|| {
                    format!(
                        "Invalid {arg} value '{raw}'; expected world, alarms, stopwatch, or timers"
                    )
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
            "--data-dir" => {
                let raw = args_iter
                    .next()
                    .filter(|v| !v.trim().is_empty())
                    .ok_or_else(|| "Option --data-dir requires a directory path".to_string())?;
                options.data_dir = Some(resolve_cli_path(&raw, cwd));
            }
            other => {
                if let Some(raw) = other
                    .strip_prefix("--tab=")
                    .or_else(|| other.strip_prefix("--view="))
                {
                    options.initial_tab = Some(ClockTab::parse(raw).ok_or_else(|| {
                    format!(
                        "Invalid tab value '{raw}'; expected world, alarms, stopwatch, or timers"
                    )
                })?);
                } else if let Some(raw) = other.strip_prefix("--data-dir=") {
                    if raw.trim().is_empty() {
                        return Err("Option --data-dir requires a directory path".to_string());
                    }
                    options.data_dir = Some(resolve_cli_path(raw, cwd));
                } else {
                    return Err(format!("Unknown argument: {other}; use --help for usage"));
                }
            }
        }
    }

    if daemon_mode {
        Ok(CliAction::Daemon {
            data_dir: options.data_dir,
        })
    } else {
        Ok(CliAction::Run(options))
    }
}

fn print_help() {
    println!("Dusky Clock (Rust)");
    println!("Usage: dusky_clock [OPTIONS]\n");
    println!("Options:");
    println!("  --version, -v           Show version and exit");
    println!("  --daemon                Run headless background alarm & timer daemon");
    println!("  --tab, --view <TAB>     Open to tab: world, alarms, stopwatch, or timers");
    println!("  --data-dir <PATH>       Override the local persistent storage directory");
    println!("  --width, -w <PX>        Set initial window width (min 420)");
    println!("  --height <PX>           Set initial window height (min 500)");
    println!("  --toggle                Close an existing instance if running, otherwise launch");
    println!("  --help, -h              Show this help\n");
    println!("Behavior:");
    println!(
        "  Native Wayland/Hyprland clocks app with world clocks, alarms, stopwatch, and timers."
    );
    println!("  Re-launching focuses the running instance and optionally switches tabs.");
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

pub fn instance_lock_path() -> PathBuf {
    runtime_dir().join("dusky_clock.lock")
}

fn instance_socket_path() -> PathBuf {
    runtime_dir().join("dusky_clock.sock")
}

struct SingleInstanceGuard {
    _lock: fs::File,
}

impl SingleInstanceGuard {
    fn acquire() -> Result<Option<Self>, String> {
        let path = instance_lock_path();
        let file = OpenOptions::new()
            .read(true)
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
        .args(["dispatch", "focuswindow", "class:^dusky_clock$"])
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

    if let Some(tab) = options.initial_tab {
        payload.push_str("tab\t");
        payload.push_str(tab.as_str());
        payload.push('\n');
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
    if let Some(rest) = trimmed.strip_prefix("tab\t") {
        return ClockTab::parse(rest).map(IpcCommand::SelectTab);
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
        .name("clock-ipc".into())
        .spawn(move || {
            for incoming in listener.incoming() {
                let Ok(stream) = incoming else {
                    continue;
                };
                let _ = stream.set_read_timeout(Some(Duration::from_millis(250)));
                let mut reader = BufReader::new(stream);
                let mut line = String::new();
                let mut total_bytes = 0usize;
                while total_bytes < 4096 {
                    line.clear();
                    match reader.read_line(&mut line) {
                        Ok(0) => break,
                        Ok(n) => {
                            total_bytes += n;
                            if let Some(cmd) = parse_ipc_line(&line)
                                && sender.unbounded_send(cmd).is_err()
                            {
                                return;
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
    let cwd = env::current_dir().unwrap_or_default();
    let options = match parse_args(env::args().skip(1), &cwd) {
        Ok(CliAction::Help) => {
            print_help();
            return Ok(());
        }
        Ok(CliAction::Version) => {
            println!("dusky_clock {}", env!("CARGO_PKG_VERSION"));
            return Ok(());
        }
        Ok(CliAction::Daemon { data_dir }) => {
            // Headless daemon bypasses GPU, fonts, Wayland, and GUI instance locks completely.
            if let Err(error) = service::run_daemon(data_dir.as_deref()) {
                eprintln!("Dusky Clock daemon error: {error}");
                std::process::exit(1);
            }
            return Ok(());
        }
        Ok(CliAction::Run(options)) => options,
        Err(error) => {
            eprintln!("{error}");
            std::process::exit(2);
        }
    };

    renderer::trace_startup();

    let sock_path = instance_socket_path();
    if send_to_existing_instance(&sock_path, &options) {
        return Ok(());
    }

    let instance_guard = match SingleInstanceGuard::acquire() {
        Ok(Some(guard)) => guard,
        Ok(None) => {
            // Another GUI instance may be starting up, or the daemon briefly probed `dusky_clock.lock`.
            let mut acquired = None;
            for _ in 0..10 {
                std::thread::sleep(Duration::from_millis(25));
                if send_to_existing_instance(&sock_path, &options) {
                    return Ok(());
                }
                if let Ok(Some(guard)) = SingleInstanceGuard::acquire() {
                    acquired = Some(guard);
                    break;
                }
            }
            match acquired {
                Some(guard) => guard,
                None => return Ok(()),
            }
        }
        Err(error) => {
            eprintln!("Could not start Dusky Clock: {error}");
            std::process::exit(1);
        }
    };

    // Pin compositor GPU drivers strictly before spawning any IPC, worker, or Iced threads.
    gpu::optimize_environment();
    renderer::trace_phase("gpu-ready");

    let _ = fs::remove_file(&sock_path);
    let socket_guard = match UnixListener::bind(&sock_path) {
        Ok(listener) => {
            let (tx, rx) = mpsc::unbounded();
            if let Ok(mut slot) = IPC_RECEIVER.lock() {
                *slot = Some(rx);
            }
            spawn_ipc_listener(listener, tx);
            Some(SocketGuard(sock_path))
        }
        Err(error) => {
            eprintln!("Warning: could not bind dusky_clock IPC socket: {error}");
            None
        }
    };

    // Park any active background daemon (stopping its audio & finishing in-flight writes)
    // before reading state.json so the GUI takes clean foreground ownership.
    service::notify_daemon(options.data_dir.as_deref(), service::DaemonCommand::GuiOpen);

    fonts::initialize();
    renderer::trace_phase("fonts-ready");

    let saved_size = storage::load_saved_window_size(options.data_dir.as_deref());
    let (init_width, init_height) = options.resolved_window_size(saved_size);

    let window_settings = iced::window::Settings {
        size: iced::Size::new(init_width, init_height),
        min_size: Some(iced::Size::new(MIN_WIDTH, MIN_HEIGHT)),
        resizable: true,
        decorations: false,
        platform_specific: iced_core::window::settings::PlatformSpecific {
            application_id: "dusky_clock".into(),
            override_redirect: false,
        },
        exit_on_close_request: false,
        ..Default::default()
    };

    let launch = options.clone();
    let run_result = iced::application(
        move || ClockApp::boot(launch.clone()),
        ClockApp::update,
        ClockApp::view,
    )
    .title("Dusky Clock")
    .window(window_settings)
    .executor::<BackgroundExecutor>()
    .default_font(iced_core::Font::with_name(fonts::DEFAULT_FAMILY))
    .subscription(ClockApp::subscription)
    .theme(app_theme)
    .style(app_style)
    .run();

    // Release GUI socket and single-instance lock strictly BEFORE notifying the daemon,
    // ensuring the daemon immediately observes `dusky_clock.lock` unlocked upon waking.
    drop(socket_guard);
    drop(instance_guard);
    service::notify_daemon(
        options.data_dir.as_deref(),
        service::DaemonCommand::GuiClosed,
    );

    run_result
}

fn app_style(app: &ClockApp, _theme: &iced_core::Theme) -> iced_core::theme::Style {
    iced_core::theme::Style {
        background_color: app.theme.bg,
        text_color: app.theme.fg,
    }
}

fn app_theme(app: &ClockApp) -> iced_core::Theme {
    let palette = app.theme;
    iced_core::Theme::custom(
        "Matugen",
        iced_core::theme::Palette {
            background: palette.bg,
            text: palette.fg,
            primary: palette.accent,
            success: palette.profiles[0],
            warning: palette.tertiary,
            danger: palette.danger,
        },
    )
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn cli_parses_tabs_geometry_and_data_dir() {
        let cwd = Path::new("/tmp/work");
        let parsed = parse_args(
            [
                "--tab".into(),
                "timers".into(),
                "-w".into(),
                "820".into(),
                "--height".into(),
                "620".into(),
                "--data-dir".into(),
                "clock_data".into(),
            ],
            cwd,
        )
        .unwrap();

        assert_eq!(
            parsed,
            CliAction::Run(LaunchOptions {
                initial_tab: Some(ClockTab::Timers),
                win_width: Some(820.0),
                win_height: Some(620.0),
                data_dir: Some(PathBuf::from("/tmp/work/clock_data")),
                toggle: false,
            })
        );

        let via_view = parse_args(["--view=stopwatch".into(), "--toggle".into()], cwd).unwrap();
        assert_eq!(
            via_view,
            CliAction::Run(LaunchOptions {
                initial_tab: Some(ClockTab::Stopwatch),
                win_width: None,
                win_height: None,
                data_dir: None,
                toggle: true,
            })
        );
    }

    #[test]
    fn cli_parses_daemon_mode_and_data_dir() {
        let cwd = Path::new("/tmp/work");
        assert_eq!(
            parse_args(["--daemon".into()], cwd).unwrap(),
            CliAction::Daemon { data_dir: None }
        );
        assert_eq!(
            parse_args(
                ["--daemon".into(), "--data-dir".into(), "state".into()],
                cwd
            )
            .unwrap(),
            CliAction::Daemon {
                data_dir: Some(PathBuf::from("/tmp/work/state")),
            }
        );
    }

    #[test]
    fn resolved_window_size_prioritizes_cli_over_saved_and_defaults() {
        let default_opts = LaunchOptions::default();
        assert_eq!(
            default_opts.resolved_window_size(None),
            (DEFAULT_WIDTH, DEFAULT_HEIGHT)
        );
        assert_eq!(
            default_opts.resolved_window_size(Some((900.0, 640.0))),
            (900.0, 640.0)
        );
        assert_eq!(
            default_opts.resolved_window_size(Some((200.0, 200.0))),
            (MIN_WIDTH, MIN_HEIGHT)
        );

        let partial_cli = LaunchOptions {
            win_width: Some(880.0),
            ..Default::default()
        };
        assert_eq!(
            partial_cli.resolved_window_size(Some((900.0, 640.0))),
            (880.0, 640.0)
        );
    }

    #[test]
    fn cli_handles_help_version_and_rejects_invalid_args() {
        let cwd = Path::new("/tmp");
        assert_eq!(parse_args(["--help".into()], cwd).unwrap(), CliAction::Help);
        assert_eq!(
            parse_args(["--version".into()], cwd).unwrap(),
            CliAction::Version
        );
        assert!(parse_args(["--tab".into(), "calendar".into()], cwd).is_err());
        assert!(parse_args(["--width".into(), "-10".into()], cwd).is_err());
        assert!(parse_args(["--bogus".into()], cwd).is_err());
    }

    #[test]
    fn ipc_round_trips_commands() {
        let options = LaunchOptions {
            initial_tab: Some(ClockTab::Alarms),
            ..Default::default()
        };
        let payload = format_ipc_payload(&options);
        let cmds: Vec<IpcCommand> = payload.lines().filter_map(parse_ipc_line).collect();
        assert_eq!(
            cmds,
            vec![IpcCommand::SelectTab(ClockTab::Alarms), IpcCommand::Focus]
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
