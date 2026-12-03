mod audio;
mod config;
mod dsp;
mod input;
mod inspect;
mod sample_pack;
mod tui;

use std::env;
use std::ffi::c_void;
use std::fs::{self, File, OpenOptions};
use std::io::{self, Write};
use std::os::fd::{AsRawFd, RawFd};
use std::os::unix::fs::MetadataExt;
use std::os::unix::process::CommandExt;
use std::path::{Path, PathBuf};
use std::process::{Command, ExitCode, Stdio};
use std::thread;
use std::time::{Duration, Instant};

use crate::config::{Config, default_config_path, runtime_lock_path, runtime_pid_path};
use crate::dsp::AudioMode;
use crate::sample_pack::pack_has_config;

const APP_NAME: &str = "Dusky Click";
const BIN_NAME: &str = "dusky_click";

struct RuntimeLock {
    _file: File,
}

impl RuntimeLock {
    fn open_lock_file() -> Result<(File, PathBuf), String> {
        let lock_path = runtime_lock_path();
        if let Some(parent) = lock_path.parent() {
            fs::create_dir_all(parent)
                .map_err(|err| format!("Failed to create {}: {err}", parent.display()))?;
        }
        let file = OpenOptions::new()
            .create(true)
            .write(true)
            .truncate(false)
            .open(&lock_path)
            .map_err(|err| format!("Failed to open {}: {err}", lock_path.display()))?;
        Ok((file, lock_path))
    }

    fn try_acquire() -> Result<Option<Self>, String> {
        let (file, lock_path) = Self::open_lock_file()?;
        let rc = unsafe { libc::flock(file.as_raw_fd(), libc::LOCK_EX | libc::LOCK_NB) };
        if rc == 0 {
            return Ok(Some(Self { _file: file }));
        }
        let err = io::Error::last_os_error();
        if err.kind() == io::ErrorKind::WouldBlock {
            Ok(None)
        } else {
            Err(format!("Failed to lock {}: {err}", lock_path.display()))
        }
    }

    fn acquire() -> Result<Self, String> {
        let (file, lock_path) = Self::open_lock_file()?;
        let deadline = Instant::now() + Duration::from_secs(10);
        loop {
            let rc = unsafe { libc::flock(file.as_raw_fd(), libc::LOCK_EX | libc::LOCK_NB) };
            if rc == 0 {
                return Ok(Self { _file: file });
            }
            let err = io::Error::last_os_error();
            if err.kind() != io::ErrorKind::WouldBlock {
                return Err(format!("Failed to lock {}: {err}", lock_path.display()));
            }
            if Instant::now() >= deadline {
                return Err("Another dusky_click operation is still running".to_owned());
            }
            thread::sleep(Duration::from_millis(25));
        }
    }
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
struct ProcIdentity {
    pid: i32,
    starttime: u64,
}

fn read_proc_starttime(pid: i32) -> Option<u64> {
    let stat = fs::read_to_string(format!("/proc/{pid}/stat")).ok()?;
    let rest = stat.rsplit_once(") ")?.1;
    let mut fields = rest.split_whitespace();
    let state = fields.next()?;
    if state == "Z" || state == "X" {
        return None;
    }
    // Field 3 is `state` (index 0); field 22 is `starttime` (index 19).
    fields.nth(18)?.parse::<u64>().ok()
}

fn proc_is_dusky_click_daemon(pid: i32) -> bool {
    if pid <= 1 || pid == std::process::id() as i32 {
        return false;
    }
    let proc_dir = format!("/proc/{pid}");
    let Ok(meta) = fs::metadata(&proc_dir) else {
        return false;
    };
    if meta.uid() != unsafe { libc::geteuid() } {
        return false;
    }

    let Ok(exe) = fs::read_link(format!("{proc_dir}/exe")) else {
        return false;
    };
    let exe_str = exe.to_string_lossy();
    let normalized = exe_str.strip_suffix(" (deleted)").unwrap_or(&exe_str);
    let exe_name = Path::new(normalized)
        .file_name()
        .and_then(|s| s.to_str())
        .unwrap_or("");
    if exe_name != BIN_NAME {
        return false;
    }

    let Ok(cmdline) = fs::read(format!("{proc_dir}/cmdline")) else {
        return false;
    };
    let args: Vec<&[u8]> = cmdline.split(|&b| b == 0).filter(|s| !s.is_empty()).collect();
    let mut i = 1usize;
    while i < args.len() {
        match args[i] {
            b"--config" => {
                // Skip option value so a config filename named "run" does not false-match.
                i += 2;
            }
            b"--daemon-ready-fd" | b"run" => return true,
            _ => {
                i += 1;
            }
        }
    }
    false
}

fn identity_alive(id: ProcIdentity) -> bool {
    let Some(actual_start) = read_proc_starttime(id.pid) else {
        return false;
    };
    actual_start == id.starttime && proc_is_dusky_click_daemon(id.pid)
}

fn read_pid_record() -> Option<ProcIdentity> {
    let text = fs::read_to_string(runtime_pid_path()).ok()?;
    let mut parts = text.split_whitespace();
    let pid: i32 = parts.next()?.parse().ok()?;
    let starttime: u64 = parts.next()?.parse().ok()?;
    Some(ProcIdentity { pid, starttime })
}

fn write_pid_record(id: ProcIdentity) -> Result<(), String> {
    let path = runtime_pid_path();
    let tmp = path.with_extension(format!("pid.{}.tmp", std::process::id()));
    let content = format!("{} {}\n", id.pid, id.starttime);
    fs::write(&tmp, content)
        .map_err(|err| format!("Failed to write {}: {err}", tmp.display()))?;
    fs::rename(&tmp, &path)
        .map_err(|err| format!("Failed to replace {}: {err}", path.display()))
}

fn find_running_daemons() -> Vec<ProcIdentity> {
    let mut found = Vec::new();
    if let Some(id) = read_pid_record()
        && identity_alive(id)
    {
        found.push(id);
        return found;
    }

    // Fallback scan across /proc for orphaned daemons belonging to our UID.
    let Ok(entries) = fs::read_dir("/proc") else {
        return found;
    };
    for entry in entries.flatten() {
        let name = entry.file_name();
        let Ok(pid) = name.to_string_lossy().parse::<i32>() else {
            continue;
        };
        if proc_is_dusky_click_daemon(pid)
            && let Some(starttime) = read_proc_starttime(pid)
        {
            found.push(ProcIdentity { pid, starttime });
        }
    }
    found
}

pub fn daemon_is_running() -> bool {
    !find_running_daemons().is_empty()
}

pub fn configured_pack_available(cfg: &Config) -> bool {
    cfg.effective_soundpack_path()
        .ok()
        .is_some_and(|p| pack_has_config(&p))
}

fn active_profile_summary(cfg: &Config) -> String {
    match cfg.audio_mode() {
        AudioMode::Soundpack => {
            if configured_pack_available(cfg) {
                format!("pack: {}", cfg.audio.soundpack)
            } else {
                format!(
                    "fallback: {} (pack '{}' missing)",
                    cfg.audio.preset, cfg.audio.soundpack
                )
            }
        }
        AudioMode::Procedural => format!("procedural: {}", cfg.audio.preset),
    }
}

fn active_notify_summary(cfg: &Config) -> String {
    match cfg.audio_mode() {
        AudioMode::Soundpack => {
            if configured_pack_available(cfg) {
                format!("Enabled ({})", cfg.audio.soundpack)
            } else {
                format!("Enabled ({} fallback)", cfg.audio.preset)
            }
        }
        AudioMode::Procedural => format!("Enabled ({})", cfg.audio.preset),
    }
}

fn stop_identity(id: ProcIdentity) -> Result<(), String> {
    if !identity_alive(id) {
        unsafe {
            libc::waitpid(id.pid, std::ptr::null_mut(), libc::WNOHANG);
        }
        return Ok(());
    }
    let _ = unsafe { libc::kill(id.pid, libc::SIGTERM) };
    for _ in 0..150 {
        if !identity_alive(id) {
            unsafe {
                libc::waitpid(id.pid, std::ptr::null_mut(), libc::WNOHANG);
            }
            return Ok(());
        }
        thread::sleep(Duration::from_millis(20));
    }
    if identity_alive(id) {
        let _ = unsafe { libc::kill(id.pid, libc::SIGKILL) };
        for _ in 0..20 {
            if !identity_alive(id) {
                unsafe {
                    libc::waitpid(id.pid, std::ptr::null_mut(), libc::WNOHANG);
                }
                return Ok(());
            }
            thread::sleep(Duration::from_millis(50));
        }
    }
    if identity_alive(id) {
        Err(format!("Daemon PID {} did not exit", id.pid))
    } else {
        unsafe {
            libc::waitpid(id.pid, std::ptr::null_mut(), libc::WNOHANG);
        }
        Ok(())
    }
}

fn update_state_file(cfg: &Config, active: bool) {
    let Ok(path) = cfg.effective_state_path() else {
        return;
    };
    if let Some(parent) = path.parent() {
        let _ = fs::create_dir_all(parent);
    }
    let tmp = path.with_file_name(format!(
        ".{}.{}.tmp",
        path.file_name().and_then(|s| s.to_str()).unwrap_or("dusky_click"),
        std::process::id()
    ));
    let body = if active { "True\n" } else { "False\n" };
    if fs::write(&tmp, body).is_ok() {
        let _ = fs::rename(&tmp, &path);
    }
}

fn notify_user(cfg: &Config, body: &str) {
    if !cfg.general.notifications {
        return;
    }
    let mut cmd = Command::new("notify-send");
    cmd.args([
        "-t",
        "2000",
        "-h",
        "string:x-canonical-private-synchronous:dusky_click",
        "--app-name",
        APP_NAME,
        APP_NAME,
        body,
    ])
    .stdin(Stdio::null())
    .stdout(Stdio::null())
    .stderr(Stdio::null());
    unsafe {
        cmd.pre_exec(|| {
            let mut empty: libc::sigset_t = std::mem::zeroed();
            libc::sigemptyset(&mut empty);
            libc::pthread_sigmask(libc::SIG_SETMASK, &empty, std::ptr::null_mut());
            Ok(())
        });
    }
    // Spawn synchronously so short-lived CLI calls deliver reliably, then reap on a detached thread
    // so long-lived TUI toggles never accumulate zombie children.
    if let Ok(mut child) = cmd.spawn() {
        let _ = thread::Builder::new()
            .name("notify-reaper".to_owned())
            .spawn(move || {
                let _ = child.wait();
            });
    }
}

fn spawn_detached_daemon(config_path: &Path) -> Result<ProcIdentity, String> {
    let exe = env::current_exe()
        .map_err(|err| format!("Failed to locate current executable: {err}"))?;

    let mut fds = [0 as libc::c_int; 2];
    if unsafe { libc::pipe2(fds.as_mut_ptr(), libc::O_CLOEXEC) } != 0 {
        return Err(format!("pipe2 failed: {}", io::Error::last_os_error()));
    }
    let read_fd = fds[0];
    let write_fd = fds[1];

    let mut cmd = Command::new(&exe);
    cmd.arg("--config")
        .arg(config_path)
        .arg("run")
        .arg("--daemon-ready-fd")
        .arg(write_fd.to_string())
        .stdin(Stdio::null())
        .stdout(Stdio::null())
        .stderr(Stdio::null());

    unsafe {
        cmd.pre_exec(move || {
            let mut empty: libc::sigset_t = std::mem::zeroed();
            libc::sigemptyset(&mut empty);
            libc::pthread_sigmask(libc::SIG_SETMASK, &empty, std::ptr::null_mut());

            if libc::setsid() < 0 {
                return Err(io::Error::last_os_error());
            }
            // Clear FD_CLOEXEC only on the readiness pipe write end.
            let flags = libc::fcntl(write_fd, libc::F_GETFD);
            if flags < 0 {
                return Err(io::Error::last_os_error());
            }
            if libc::fcntl(write_fd, libc::F_SETFD, flags & !libc::FD_CLOEXEC) < 0 {
                return Err(io::Error::last_os_error());
            }
            Ok(())
        });
    }

    let spawn_res = cmd.spawn();
    unsafe {
        libc::close(write_fd);
    }

    let mut child = match spawn_res {
        Ok(c) => c,
        Err(err) => {
            unsafe {
                libc::close(read_fd);
            }
            return Err(format!("Failed to spawn daemon: {err}"));
        }
    };

    let pid = child.id() as i32;
    let deadline = Instant::now() + Duration::from_secs(10);
    let mut pfd = libc::pollfd {
        fd: read_fd,
        events: libc::POLLIN,
        revents: 0,
    };
    let poll_rc = loop {
        let remaining_ms = deadline
            .saturating_duration_since(Instant::now())
            .as_millis()
            .min(i32::MAX as u128) as libc::c_int;
        let rc = unsafe { libc::poll(&mut pfd, 1, remaining_ms) };
        if rc < 0 && io::Error::last_os_error().kind() == io::ErrorKind::Interrupted {
            continue;
        }
        break rc;
    };

    let mut msg_buf = Vec::with_capacity(256);
    if poll_rc > 0 {
        let mut chunk = [0u8; 256];
        loop {
            let n = unsafe {
                libc::read(read_fd, chunk.as_mut_ptr().cast::<c_void>(), chunk.len())
            };
            if n <= 0 {
                break;
            }
            msg_buf.extend_from_slice(&chunk[..n as usize]);
            if msg_buf.len() >= 1024 {
                break;
            }
        }
    }
    unsafe {
        libc::close(read_fd);
    }

    let response = String::from_utf8_lossy(&msg_buf).trim().to_owned();
    if poll_rc == 0 {
        let _ = child.kill();
        let _ = child.wait();
        return Err("Daemon did not confirm readiness within 10 seconds".to_owned());
    }
    if response != "OK" {
        let _ = child.wait();
        if let Some(detail) = response.strip_prefix("ERR:") {
            return Err(detail.trim().to_owned());
        }
        return Err("Daemon exited before confirming readiness".to_owned());
    }

    let starttime = read_proc_starttime(pid)
        .ok_or_else(|| "Daemon exited immediately after startup".to_owned())?;
    Ok(ProcIdentity { pid, starttime })
}

fn start_locked(config_path: &Path, cfg: &Config, quiet: bool) -> Result<bool, String> {
    let running = find_running_daemons();
    if !running.is_empty() {
        if !quiet {
            println!("Dusky Click is already running (PID {}).", running[0].pid);
        }
        return Ok(false);
    }

    let id = spawn_detached_daemon(config_path)?;
    write_pid_record(id)?;
    update_state_file(cfg, true);
    if !quiet {
        println!(
            "Dusky Click enabled (PID {}, {}).",
            id.pid,
            active_profile_summary(cfg)
        );
    }
    Ok(true)
}

fn stop_locked(cfg: &Config, quiet: bool) -> Result<bool, String> {
    let running = find_running_daemons();
    if running.is_empty() {
        let _ = fs::remove_file(runtime_pid_path());
        update_state_file(cfg, false);
        if !quiet {
            println!("Dusky Click is not running.");
        }
        return Ok(false);
    }

    for id in running {
        stop_identity(id)?;
    }
    let _ = fs::remove_file(runtime_pid_path());
    update_state_file(cfg, false);
    if !quiet {
        println!("Dusky Click disabled.");
    }
    Ok(true)
}

fn start_daemon_impl(config_path: &Path, quiet: bool) -> Result<bool, String> {
    Config::ensure_file_exists(config_path)?;
    let cfg = Config::load_or_default(config_path)?;
    let lock = RuntimeLock::acquire()?;
    let started = start_locked(config_path, &cfg, quiet)?;
    drop(lock);
    if started {
        notify_user(&cfg, &active_notify_summary(&cfg));
    }
    Ok(started)
}

fn stop_daemon_impl(config_path: &Path, quiet: bool) -> Result<bool, String> {
    let cfg = Config::load_or_default(config_path).unwrap_or_default();
    let lock = RuntimeLock::acquire()?;
    let stopped = stop_locked(&cfg, quiet)?;
    drop(lock);
    if stopped {
        notify_user(&cfg, "Disabled");
    }
    Ok(stopped)
}

fn toggle_daemon_impl(config_path: &Path, quiet: bool) -> Result<bool, String> {
    Config::ensure_file_exists(config_path)?;
    let cfg = Config::load_or_default(config_path)?;
    let lock = RuntimeLock::acquire()?;
    let now_running = if !find_running_daemons().is_empty() {
        stop_locked(&cfg, quiet)?;
        false
    } else {
        start_locked(config_path, &cfg, quiet)?;
        true
    };
    drop(lock);
    if now_running {
        notify_user(&cfg, &active_notify_summary(&cfg));
    } else {
        notify_user(&cfg, "Disabled");
    }
    Ok(now_running)
}

pub fn toggle_daemon_quiet(config_path: &Path) -> Result<bool, String> {
    toggle_daemon_impl(config_path, true)
}

pub fn reload_daemon_quiet() -> Result<bool, String> {
    let running = find_running_daemons();
    if running.is_empty() {
        return Ok(false);
    }
    let mut signaled = false;
    for id in running {
        let rc = unsafe { libc::kill(id.pid, libc::SIGHUP) };
        if rc == 0 {
            signaled = true;
            continue;
        }
        let err = io::Error::last_os_error();
        if err.raw_os_error() == Some(libc::ESRCH) {
            continue;
        }
        return Err(format!("Failed to send SIGHUP to PID {}: {err}", id.pid));
    }
    Ok(signaled)
}

fn run_foreground_or_daemon(
    config_path: &Path,
    debug_override: bool,
    mut ready_fd: Option<RawFd>,
) -> Result<(), String> {
    if let Err(err) = Config::ensure_file_exists(config_path) {
        input::send_ready_status(&mut ready_fd, &format!("ERR:{err}\n"));
        return Err(err);
    }
    let mut cfg = match Config::load_or_default(config_path) {
        Ok(c) => c,
        Err(err) => {
            input::send_ready_status(&mut ready_fd, &format!("ERR:{err}\n"));
            return Err(err);
        }
    };
    if debug_override {
        cfg.general.debug = true;
    }

    let my_pid = std::process::id() as i32;
    let my_start = read_proc_starttime(my_pid);
    let mut ready_confirmed = ready_fd.is_none();

    // If invoked directly in foreground (`dusky_click run`), guard against duplicates and record PID & state.
    if ready_fd.is_none() {
        let lock = RuntimeLock::acquire()?;
        let running = find_running_daemons();
        if let Some(first) = running.first() {
            return Err(format!(
                "Dusky Click is already running (PID {}). Stop it first with `dusky_click stop`.",
                first.pid
            ));
        }
        if let Some(start) = my_start {
            let _ = write_pid_record(ProcIdentity {
                pid: my_pid,
                starttime: start,
            });
        }
        update_state_file(&cfg, true);
        drop(lock);
    }

    let run_res = input::run_daemon(
        config_path,
        cfg.clone(),
        debug_override,
        ready_fd,
        &mut ready_confirmed,
    );

    // Cleanly release PID record and state file only if this instance actually started
    // and no lifecycle command (such as `dusky_click stop` or `toggle`) currently holds
    // RuntimeLock while waiting for this process to exit.
    if ready_confirmed && let Ok(Some(_lock)) = RuntimeLock::try_acquire() {
        if let (Some(rec), Some(start)) = (read_pid_record(), my_start)
            && rec.pid == my_pid
            && rec.starttime == start
        {
            let _ = fs::remove_file(runtime_pid_path());
        }
        if find_running_daemons().is_empty() {
            let _ = fs::remove_file(runtime_pid_path());
            let latest_cfg = Config::load_or_default(config_path).unwrap_or(cfg);
            update_state_file(&latest_cfg, false);
        }
    }

    run_res
}

fn print_status(config_path: &Path) -> ExitCode {
    let cfg = Config::load_or_default(config_path).unwrap_or_default();
    let running = find_running_daemons();
    let state_path = cfg
        .effective_state_path()
        .map(|p| p.display().to_string())
        .unwrap_or_else(|_| "<unresolved>".to_owned());

    let exit_code = if let Some(first) = running.first() {
        println!("status: running");
        println!("pid:    {}", first.pid);
        ExitCode::SUCCESS
    } else {
        println!("status: stopped");
        ExitCode::from(3)
    };

    println!("mode:   {}", cfg.audio.mode);
    if cfg.audio_mode() == AudioMode::Soundpack {
        if configured_pack_available(&cfg) {
            println!("pack:   {}", cfg.audio.soundpack);
        } else {
            println!(
                "pack:   {} (missing; fallback to procedural)",
                cfg.audio.soundpack
            );
        }
    }
    println!("preset: {}", cfg.audio.preset);
    println!("config: {}", config_path.display());
    println!("state:  {state_path}");

    exit_code
}

fn print_help() {
    println!(
        "{BIN_NAME} {} — Native low-latency dual-mode procedural & sample-pack keyboard sound engine\n\
         \n\
         USAGE:\n\
         \x20   {BIN_NAME} [--config <PATH>] [COMMAND]\n\
         \n\
         COMMANDS:\n\
         \x20   (none), toggle    Toggle the background daemon on or off\n\
         \x20   start             Start the background daemon\n\
         \x20   stop              Stop the running daemon\n\
         \x20   status            Show running state, active mode/pack/preset, and paths\n\
         \x20   reload            Live-reload configuration and active soundpack (SIGHUP)\n\
         \x20   run [--debug]     Run in the foreground (optional per-keypress latency output)\n\
         \x20   tui               Open the interactive terminal configurator\n\
         \x20   devices           Inspect input devices and filter classification\n\
         \n\
         OPTIONS:\n\
         \x20   --config <PATH>   Use a custom config.toml path\n\
         \x20   -h, --help        Show this help message\n\
         \x20   -V, --version     Show version information",
        env!("CARGO_PKG_VERSION")
    );
}

fn parse_and_dispatch() -> Result<ExitCode, String> {
    let raw_args: Vec<String> = env::args().skip(1).collect();
    let mut config_override: Option<PathBuf> = None;
    let mut positional: Vec<String> = Vec::new();
    let mut debug_override = false;
    let mut ready_fd: Option<RawFd> = None;

    let mut i = 0;
    while i < raw_args.len() {
        match raw_args[i].as_str() {
            "-h" | "--help" => {
                print_help();
                return Ok(ExitCode::SUCCESS);
            }
            "-V" | "--version" => {
                println!("{BIN_NAME} {}", env!("CARGO_PKG_VERSION"));
                return Ok(ExitCode::SUCCESS);
            }
            "--config" => {
                i += 1;
                let val = raw_args
                    .get(i)
                    .ok_or_else(|| "Missing argument after --config".to_owned())?;
                config_override = Some(PathBuf::from(val));
            }
            "--debug" => {
                debug_override = true;
            }
            "--daemon-ready-fd" => {
                i += 1;
                let val = raw_args
                    .get(i)
                    .ok_or_else(|| "Missing argument after --daemon-ready-fd".to_owned())?;
                let fd: RawFd = val
                    .parse()
                    .map_err(|_| format!("Invalid --daemon-ready-fd value: {val}"))?;
                ready_fd = Some(fd);
            }
            arg if arg.starts_with('-') => {
                return Err(format!("Unknown option: {arg} (try --help)"));
            }
            arg => positional.push(arg.to_owned()),
        }
        i += 1;
    }

    if unsafe { libc::geteuid() } == 0 {
        return Err(format!("Run {BIN_NAME} as the desktop user, not root."));
    }

    let config_path = match config_override {
        Some(p) => p,
        None => default_config_path()?,
    };

    let cmd = positional.first().map(String::as_str).unwrap_or("toggle");
    if positional.len() > 1 {
        return Err(format!(
            "Unexpected extra argument: {} (try --help)",
            positional[1]
        ));
    }

    match cmd {
        "toggle" => {
            toggle_daemon_impl(&config_path, false)?;
            Ok(ExitCode::SUCCESS)
        }
        "start" => {
            start_daemon_impl(&config_path, false)?;
            Ok(ExitCode::SUCCESS)
        }
        "stop" => {
            stop_daemon_impl(&config_path, false)?;
            Ok(ExitCode::SUCCESS)
        }
        "status" => Ok(print_status(&config_path)),
        "reload" => {
            if reload_daemon_quiet()? {
                println!("Reload signal (SIGHUP) sent to running Dusky Click daemon.");
                Ok(ExitCode::SUCCESS)
            } else {
                Err("Dusky Click is not running.".to_owned())
            }
        }
        "run" => {
            run_foreground_or_daemon(&config_path, debug_override, ready_fd)?;
            Ok(ExitCode::SUCCESS)
        }
        "tui" => {
            tui::run_tui(&config_path)?;
            Ok(ExitCode::SUCCESS)
        }
        "devices" => {
            let cfg = Config::load_or_default(&config_path)?;
            inspect::run_inspect(&cfg)?;
            Ok(ExitCode::SUCCESS)
        }
        other => Err(format!("Unknown command: {other} (try --help)")),
    }
}

fn main() -> ExitCode {
    match parse_and_dispatch() {
        Ok(code) => code,
        Err(err) => {
            let _ = writeln!(io::stderr(), "[ERROR] {err}");
            ExitCode::FAILURE
        }
    }
}
