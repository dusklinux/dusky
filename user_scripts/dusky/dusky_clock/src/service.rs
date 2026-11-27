//! On-demand `systemd --user` lifecycle management and headless `--daemon` runtime.
//!
//! Responsibilities:
//! - Atomically deploy `~/.config/systemd/user/dusky_clock.service` from the
//! embedded unit template when missing or outdated (skipped with `--data-dir`).
//! - Serialize `systemctl --user enable --now` / `disable --now` reconciliation
//! from the GUI via a single lazy background worker thread.
//! - Run the headless `--daemon` process using `CLOCK_REALTIME` `timerfd` +
//! `libc::poll` + non-blocking signal pipe, yielding alert ownership cleanly
//! whenever the GUI holds `dusky_clock.lock`, and self-disabling cleanly
//! without cgroup self-termination once all background work completes.

use crate::model::alarm::{AlarmStore, RingingAlarm};
use crate::model::alerts::AlertManager;
use crate::model::format_clock_time;
use crate::model::timer::{CompletedTimerNotice, TimerStore, format_duration_compact};
use crate::storage::{self, PersistedState};
use chrono::Local;
use std::env;
use std::fs::{self, File, OpenOptions};
use std::io::{BufRead, BufReader, ErrorKind, Write};
use std::os::fd::{AsRawFd, RawFd};
use std::os::unix::fs::PermissionsExt;
use std::os::unix::net::{UnixListener, UnixStream};
use std::path::{Path, PathBuf};
use std::process::{Command, Output, Stdio};
use std::sync::atomic::{AtomicI32, AtomicU64, Ordering};
use std::sync::mpsc;
use std::thread::{self, JoinHandle};
use std::time::{Duration, Instant};

pub const SERVICE_NAME: &str = "dusky_clock.service";
pub const SERVICE_UNIT_CONTENT: &str = include_str!("../dusky_clock.service");

const MAX_TIMERFD_WAIT_MS: i64 = 60_000;
const GUI_PARKED_WATCHDOG_MS: i64 = 5_000;
const DAEMON_DRAIN_TIMEOUT: Duration = Duration::from_secs(10);
const RECONCILER_FLUSH_TIMEOUT: Duration = Duration::from_secs(5);
const IPC_IO_TIMEOUT: Duration = Duration::from_millis(250);

static UNIT_WRITE_SEQ: AtomicU64 = AtomicU64::new(0);
static SIGNAL_PIPE_WRITE_FD: AtomicI32 = AtomicI32::new(-1);

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum DaemonCommand {
    GuiOpen,
    GuiClosed,
    Reload,
}

impl DaemonCommand {
    fn as_wire_line(self) -> &'static str {
        match self {
            Self::GuiOpen => "gui-open\n",
            Self::GuiClosed => "gui-closed\n",
            Self::Reload => "reload\n",
        }
    }

    fn parse(line: &str) -> Option<Self> {
        match line.trim() {
            "gui-open" => Some(Self::GuiOpen),
            "gui-closed" => Some(Self::GuiClosed),
            "reload" => Some(Self::Reload),
            _ => None,
        }
    }
}

fn fnv1a_64(bytes: &[u8]) -> u64 {
    let mut hash: u64 = 0xcbf29ce484222325;
    for &b in bytes {
        hash ^= b as u64;
        hash = hash.wrapping_mul(0x100000001b3);
    }
    hash
}

/// Returns the daemon lock file path, isolated when a custom `--data-dir` is used.
pub fn daemon_lock_path(custom_data_dir: Option<&Path>) -> PathBuf {
    match custom_data_dir {
        Some(dir) => dir.join("dusky_clock_daemon.lock"),
        None => crate::runtime_dir().join("dusky_clock_daemon.lock"),
    }
}

/// Returns the daemon IPC socket path, isolated when a custom `--data-dir` is used
/// and guaranteed to stay safely within Unix `sun_path` length limits.
pub fn daemon_socket_path(custom_data_dir: Option<&Path>) -> PathBuf {
    match custom_data_dir {
        Some(dir) => {
            let candidate = dir.join("dusky_clock_daemon.sock");
            if candidate.as_os_str().len() <= 96 {
                candidate
            } else {
                let hash = fnv1a_64(dir.to_string_lossy().as_bytes());
                crate::runtime_dir().join(format!("dusky_clock_daemon_{hash:016x}.sock"))
            }
        }
        None => crate::runtime_dir().join("dusky_clock_daemon.sock"),
    }
}

fn service_reconcile_lock_path() -> PathBuf {
    crate::runtime_dir().join("dusky_clock_service.lock")
}

pub fn systemd_user_dir() -> Option<PathBuf> {
    if let Some(xdg) = env::var_os("XDG_CONFIG_HOME")
        .filter(|v| !v.is_empty())
        .map(PathBuf::from)
        .filter(|p| p.is_absolute())
    {
        return Some(xdg.join("systemd/user"));
    }

    env::var_os("HOME")
        .filter(|v| !v.is_empty())
        .map(|home| PathBuf::from(home).join(".config/systemd/user"))
}

pub fn unit_file_path() -> Option<PathBuf> {
    systemd_user_dir().map(|dir| dir.join(SERVICE_NAME))
}

/// Atomically writes `SERVICE_UNIT_CONTENT` to `target` if missing or different.
/// Returns `Ok(true)` if the unit file was created or updated, `Ok(false)` if unchanged.
pub fn deploy_unit_file_to(target: &Path) -> Result<bool, String> {
    if let Ok(existing) = fs::read_to_string(target)
        && existing == SERVICE_UNIT_CONTENT
    {
        return Ok(false);
    }

    let parent = target
        .parent()
        .ok_or_else(|| format!("Invalid unit path {}", target.display()))?;
    fs::create_dir_all(parent)
        .map_err(|e| format!("Could not create {}: {e}", parent.display()))?;

    let seq = UNIT_WRITE_SEQ.fetch_add(1, Ordering::Relaxed);
    let tmp = parent.join(format!(".{SERVICE_NAME}.{}.{seq}.tmp", std::process::id()));

    let write_res = (|| -> std::io::Result<()> {
        let mut file = File::create(&tmp)?;
        file.write_all(SERVICE_UNIT_CONTENT.as_bytes())?;
        file.flush()?;
        file.sync_all()?;
        fs::set_permissions(&tmp, fs::Permissions::from_mode(0o644))?;
        fs::rename(&tmp, target)?;
        Ok(())
    })();

    if let Err(err) = write_res {
        let _ = fs::remove_file(&tmp);
        return Err(format!("Could not write {}: {err}", target.display()));
    }

    Ok(true)
}

pub fn deploy_user_unit() -> Result<bool, String> {
    let target =
        unit_file_path().ok_or_else(|| "Could not resolve ~/.config/systemd/user".to_string())?;
    deploy_unit_file_to(&target)
}

fn run_systemctl_user(args: &[&str]) -> Option<Output> {
    let mut cmd = Command::new("systemctl");
    cmd.arg("--user")
        .args(args)
        .stdin(Stdio::null())
        .stdout(Stdio::piped())
        .stderr(Stdio::piped());
    cmd.output().ok()
}

fn systemd_user_available() -> bool {
    run_systemctl_user(&["show-environment"]).is_some_and(|out| out.status.success())
}

fn is_service_enabled() -> bool {
    run_systemctl_user(&["is-enabled", SERVICE_NAME]).is_some_and(|out| out.status.success())
}

fn is_service_active() -> bool {
    run_systemctl_user(&["is-active", "--quiet", SERVICE_NAME])
        .is_some_and(|out| out.status.success())
}

struct ServiceLockGuard {
    _file: File,
}

fn acquire_service_lock() -> Option<ServiceLockGuard> {
    let path = service_reconcile_lock_path();
    let file = OpenOptions::new()
        .read(true)
        .write(true)
        .create(true)
        .truncate(false)
        .open(&path)
        .ok()?;
    file.lock().ok()?;
    Some(ServiceLockGuard { _file: file })
}

/// Synchronously ensures `dusky_clock.service` is deployed + enabled + active when
/// `needed == true`, or disabled + stopped when `needed == false`.
pub fn reconcile_service_sync(needed: bool) -> Result<(), String> {
    if !systemd_user_available() {
        return Ok(());
    }

    let _service_lock = acquire_service_lock();

    if needed {
        let unit_changed = deploy_user_unit()?;
        if unit_changed {
            let _ = run_systemctl_user(&["daemon-reload"]);
        }
        if !is_service_enabled() || !is_service_active() {
            let out = run_systemctl_user(&["enable", "--now", SERVICE_NAME])
                .ok_or_else(|| "Could not invoke systemctl --user".to_string())?;
            if !out.status.success() {
                let stderr = String::from_utf8_lossy(&out.stderr);
                return Err(format!(
                    "systemctl --user enable --now {SERVICE_NAME} failed: {}",
                    stderr.trim()
                ));
            }
        }
    } else if is_service_enabled() || is_service_active() {
        let out = run_systemctl_user(&["disable", "--now", SERVICE_NAME])
            .ok_or_else(|| "Could not invoke systemctl --user".to_string())?;
        if !out.status.success() {
            let stderr = String::from_utf8_lossy(&out.stderr);
            return Err(format!(
                "systemctl --user disable --now {SERVICE_NAME} failed: {}",
                stderr.trim()
            ));
        }
    }

    Ok(())
}

enum ReconcileCmd {
    Reconcile(bool),
    Shutdown(mpsc::SyncSender<()>),
}

/// Single serialized background worker used by the GUI to reconcile `dusky_clock.service`
/// without blocking Iced rendering and without out-of-order `systemctl` races.
pub struct ServiceReconciler {
    enabled: bool,
    tx: Option<mpsc::Sender<ReconcileCmd>>,
    handle: Option<JoinHandle<()>>,
    last_requested: Option<bool>,
}

impl ServiceReconciler {
    pub fn new(enabled: bool) -> Self {
        Self {
            enabled,
            tx: None,
            handle: None,
            last_requested: None,
        }
    }

    fn ensure_worker(&mut self) -> Option<&mpsc::Sender<ReconcileCmd>> {
        if self.tx.is_none() {
            let (tx, rx) = mpsc::channel();
            let handle = thread::Builder::new()
                .name("clock-systemd".into())
                .spawn(move || run_reconciler_worker(rx))
                .ok()?;
            self.tx = Some(tx);
            self.handle = Some(handle);
        }
        self.tx.as_ref()
    }

    /// Requests asynchronous reconciliation toward `needed` (`true` = enable+start, `false` = disable+stop).
    pub fn request(&mut self, needed: bool) {
        if !self.enabled {
            return;
        }
        if self.last_requested == Some(needed) {
            return;
        }
        self.last_requested = Some(needed);
        if let Some(tx) = self.ensure_worker() {
            let _ = tx.send(ReconcileCmd::Reconcile(needed));
        }
    }

    /// Flushes a final desired service state and cleanly joins the reconciler worker.
    pub fn flush_and_shutdown(&mut self, final_needed: bool) {
        if !self.enabled {
            return;
        }
        self.last_requested = Some(final_needed);
        if let Some(tx) = self.ensure_worker() {
            let (ack_tx, ack_rx) = mpsc::sync_channel(1);
            let _ = tx.send(ReconcileCmd::Reconcile(final_needed));
            let _ = tx.send(ReconcileCmd::Shutdown(ack_tx));
            let _ = ack_rx.recv_timeout(RECONCILER_FLUSH_TIMEOUT);
        }
        self.tx = None;
        if let Some(handle) = self.handle.take() {
            let _ = handle.join();
        }
    }
}

impl Drop for ServiceReconciler {
    fn drop(&mut self) {
        if let Some(tx) = self.tx.take() {
            let (ack_tx, ack_rx) = mpsc::sync_channel(1);
            let _ = tx.send(ReconcileCmd::Shutdown(ack_tx));
            let _ = ack_rx.recv_timeout(Duration::from_secs(2));
        }
        if let Some(handle) = self.handle.take() {
            let _ = handle.join();
        }
    }
}

fn run_reconciler_worker(rx: mpsc::Receiver<ReconcileCmd>) {
    while let Ok(cmd) = rx.recv() {
        match cmd {
            ReconcileCmd::Reconcile(mut latest_needed) => {
                let mut shutdown_ack = None;
                // Coalesce bursty toggles into the final desired state in strict FIFO order.
                while let Ok(next) = rx.try_recv() {
                    match next {
                        ReconcileCmd::Reconcile(val) => latest_needed = val,
                        ReconcileCmd::Shutdown(ack) => {
                            shutdown_ack = Some(ack);
                            break;
                        }
                    }
                }
                if let Err(err) = reconcile_service_sync(latest_needed) {
                    eprintln!("Warning: {err}");
                }
                if let Some(ack) = shutdown_ack {
                    let _ = ack.send(());
                    break;
                }
            }
            ReconcileCmd::Shutdown(ack) => {
                let _ = ack.send(());
                break;
            }
        }
    }
}

/// Sends a synchronous handoff/reload notification to the running daemon over
/// `dusky_clock_daemon.sock`. Returns `true` if acknowledged by a live daemon.
pub fn notify_daemon(custom_data_dir: Option<&Path>, cmd: DaemonCommand) -> bool {
    let sock_path = daemon_socket_path(custom_data_dir);
    let Ok(mut stream) = UnixStream::connect(&sock_path) else {
        return false;
    };
    let _ = stream.set_write_timeout(Some(IPC_IO_TIMEOUT));
    let _ = stream.set_read_timeout(Some(IPC_IO_TIMEOUT));

    if stream.write_all(cmd.as_wire_line().as_bytes()).is_err() {
        return false;
    }
    let _ = stream.flush();

    let mut reader = BufReader::new(stream);
    let mut ack = String::new();
    match reader.read_line(&mut ack) {
        Ok(n) if n > 0 => ack.trim() == "ok",
        _ => false,
    }
}

/// Probes `dusky_clock.lock` with a non-blocking shared lock to detect whether the
/// interactive GUI process currently owns foreground evaluation and alerts.
pub fn is_gui_running() -> bool {
    let lock_path = crate::instance_lock_path();
    let Ok(file) = OpenOptions::new().read(true).open(&lock_path) else {
        return false;
    };
    match file.try_lock_shared() {
        Ok(()) => false,
        Err(fs::TryLockError::WouldBlock) => true,
        Err(_) => false,
    }
}

struct DaemonInstanceGuard {
    _file: File,
}

impl DaemonInstanceGuard {
    fn acquire(path: &Path) -> Result<Option<Self>, String> {
        if let Some(parent) = path.parent() {
            fs::create_dir_all(parent)
                .map_err(|e| format!("Could not create {}: {e}", parent.display()))?;
        }
        let file = OpenOptions::new()
            .read(true)
            .write(true)
            .create(true)
            .truncate(false)
            .open(path)
            .map_err(|e| format!("Could not open {}: {e}", path.display()))?;
        match file.try_lock() {
            Ok(()) => Ok(Some(Self { _file: file })),
            Err(fs::TryLockError::WouldBlock) => Ok(None),
            Err(e) => Err(format!("Could not lock {}: {e}", path.display())),
        }
    }
}

struct DaemonSocketGuard(PathBuf);

impl Drop for DaemonSocketGuard {
    fn drop(&mut self) {
        let _ = fs::remove_file(&self.0);
    }
}

struct FdGuard(RawFd);

impl FdGuard {
    fn raw(&self) -> RawFd {
        self.0
    }
}

impl Drop for FdGuard {
    fn drop(&mut self) {
        if self.0 >= 0 {
            unsafe {
                libc::close(self.0);
            }
        }
    }
}

struct SignalPipe {
    read_fd: FdGuard,
    _write_fd: FdGuard,
}

extern "C" fn handle_termination_signal(_sig: libc::c_int) {
    let fd = SIGNAL_PIPE_WRITE_FD.load(Ordering::Relaxed);
    if fd >= 0 {
        let byte: u8 = b'S';
        unsafe {
            let _ = libc::write(fd, (&byte as *const u8).cast(), 1);
        }
    }
}

impl SignalPipe {
    fn install() -> Result<Self, String> {
        let mut fds = [-1i32; 2];
        let rc = unsafe { libc::pipe2(fds.as_mut_ptr(), libc::O_NONBLOCK | libc::O_CLOEXEC) };
        if rc != 0 {
            return Err(format!(
                "Could not create signal pipe: {}",
                std::io::Error::last_os_error()
            ));
        }

        let read_fd = FdGuard(fds[0]);
        let write_fd = FdGuard(fds[1]);
        SIGNAL_PIPE_WRITE_FD.store(write_fd.raw(), Ordering::Release);

        unsafe {
            let mut action: libc::sigaction = std::mem::zeroed();
            action.sa_sigaction = handle_termination_signal as *const () as usize;
            action.sa_flags = libc::SA_RESTART;
            libc::sigemptyset(&mut action.sa_mask);
            libc::sigaction(libc::SIGTERM, &action, std::ptr::null_mut());
            libc::sigaction(libc::SIGINT, &action, std::ptr::null_mut());
        }

        Ok(Self {
            read_fd,
            _write_fd: write_fd,
        })
    }

    fn raw_fd(&self) -> RawFd {
        self.read_fd.raw()
    }

    fn drain(&self) -> bool {
        let mut buf = [0u8; 32];
        let mut received = false;
        loop {
            let n = unsafe { libc::read(self.read_fd.raw(), buf.as_mut_ptr().cast(), buf.len()) };
            if n > 0 {
                received = true;
            } else {
                break;
            }
        }
        received
    }
}

impl Drop for SignalPipe {
    fn drop(&mut self) {
        SIGNAL_PIPE_WRITE_FD.store(-1, Ordering::Release);
    }
}

fn create_realtime_timerfd() -> Result<FdGuard, String> {
    let fd = unsafe {
        libc::timerfd_create(libc::CLOCK_REALTIME, libc::TFD_NONBLOCK | libc::TFD_CLOEXEC)
    };
    if fd < 0 {
        return Err(format!(
            "Could not create CLOCK_REALTIME timerfd: {}",
            std::io::Error::last_os_error()
        ));
    }
    Ok(FdGuard(fd))
}

fn arm_timerfd_unix_ms(fd: RawFd, target_unix_ms: Option<i64>) {
    let mut spec: libc::itimerspec = unsafe { std::mem::zeroed() };
    let flags = if let Some(target_ms) = target_unix_ms {
        let now_ms = storage::current_unix_ms();
        let clamped_ms = target_ms.clamp(
            now_ms.saturating_add(50),
            now_ms.saturating_add(MAX_TIMERFD_WAIT_MS),
        );
        spec.it_value.tv_sec = (clamped_ms / 1000) as libc::time_t;
        spec.it_value.tv_nsec = ((clamped_ms % 1000) * 1_000_000) as libc::c_long;
        libc::TFD_TIMER_ABSTIME | libc::TFD_TIMER_CANCEL_ON_SET
    } else {
        0
    };

    unsafe {
        let _ = libc::timerfd_settime(fd, flags, &spec, std::ptr::null_mut());
    }
}

fn drain_timerfd(fd: RawFd) {
    let mut expirations: u64 = 0;
    loop {
        let n = unsafe { libc::read(fd, (&mut expirations as *mut u64).cast(), 8) };
        if n <= 0 {
            // Includes EAGAIN and ECANCELED (fired on CLOCK_REALTIME jump via TFD_TIMER_CANCEL_ON_SET).
            break;
        }
    }
}

struct DaemonEvalOutcome {
    still_needed: bool,
    next_deadline_unix_ms: Option<i64>,
    use_24h: bool,
    sound_enabled: bool,
    newly_completed_timers: Vec<CompletedTimerNotice>,
    newly_fired_alarms: Vec<RingingAlarm>,
    any_ringing_with_sound: bool,
}

fn evaluate_state_once(data_dir: &Path) -> Result<DaemonEvalOutcome, String> {
    let (state, outcome) = storage::update_state_locked(data_dir, |state| {
        let now_local = Local::now();
        let now_unix_ms = now_local.timestamp_millis();
        let now_instant = Instant::now();

        let (mut timers, mut completed_to_alert, timers_mutated_startup) =
            TimerStore::from_persisted(
                &state.timers,
                &state.completed_notices,
                now_instant,
                now_unix_ms,
            );
        let tick_completed = timers.tick_at(now_instant, now_unix_ms);
        let timers_mutated_tick = !tick_completed.is_empty();
        completed_to_alert.extend(tick_completed);

        let mut alarms = AlarmStore::from_persisted(&state.alarms, &state.ringing_alarms);
        let alarm_res = alarms.reconcile_and_tick(now_local, state.last_evaluated_unix_ms);

        let mutated = timers_mutated_startup
            || timers_mutated_tick
            || alarm_res.state_changed
            || state.last_evaluated_unix_ms.is_none();

        if mutated {
            state.alarms = alarms.to_saved();
            state.ringing_alarms = alarms.ringing_to_saved();
            state.timers = timers.to_saved_at(now_instant, now_unix_ms);
            state.completed_notices = timers.notices_to_saved();
            state.last_evaluated_unix_ms = Some(now_unix_ms);
        }

        let alarm_deadline = alarms.next_deadline_unix_ms(now_local);
        let timer_deadline = timers.next_deadline_unix_ms(now_instant, now_unix_ms);
        let next_deadline_unix_ms = match (alarm_deadline, timer_deadline) {
            (Some(a), Some(b)) => Some(a.min(b)),
            (Some(a), None) => Some(a),
            (None, Some(b)) => Some(b),
            (None, None) => None,
        };

        let outcome = DaemonEvalOutcome {
            still_needed: storage::needs_background_service(state),
            next_deadline_unix_ms,
            use_24h: state.use_24h,
            sound_enabled: state.sound_enabled,
            newly_completed_timers: completed_to_alert,
            newly_fired_alarms: alarm_res.newly_fired,
            any_ringing_with_sound: alarms.any_ringing_with_sound(),
        };

        (mutated, outcome)
    })?;

    let _ = state;
    Ok(outcome)
}

fn dispatch_daemon_alerts(alerts: &mut AlertManager, outcome: &DaemonEvalOutcome) {
    alerts.reap_notifications();

    for notice in &outcome.newly_completed_timers {
        let body = format!(
            "{} ({}) has finished",
            notice.label,
            format_duration_compact(notice.initial_secs)
        );
        alerts.notify_timer_complete(
            "Timer Complete",
            &body,
            outcome.sound_enabled && notice.sound_enabled,
        );
    }

    for fired in &outcome.newly_fired_alarms {
        let time_str = format_clock_time(fired.hour, fired.minute, None, outcome.use_24h);
        let body = if fired.is_snooze_followup {
            format!("{time_str} · Snoozed alarm")
        } else {
            time_str
        };
        alerts.notify_alarm(
            &fired.label,
            &body,
            outcome.sound_enabled && fired.sound_enabled,
        );
    }

    if outcome.sound_enabled && outcome.any_ringing_with_sound {
        alerts.ensure_alarm_sound_loop();
    } else {
        alerts.stop_alarm_sound();
    }
}

fn poll_ipc_commands(listener: &UnixListener) -> Vec<DaemonCommand> {
    let mut commands = Vec::new();
    loop {
        match listener.accept() {
            Ok((mut stream, _)) => {
                let _ = stream.set_nonblocking(false);
                let _ = stream.set_read_timeout(Some(IPC_IO_TIMEOUT));
                let _ = stream.set_write_timeout(Some(IPC_IO_TIMEOUT));

                let mut line = String::new();
                let mut reader = BufReader::new(&mut stream);
                if reader.read_line(&mut line).is_ok()
                    && let Some(cmd) = DaemonCommand::parse(&line)
                {
                    commands.push(cmd);
                }
                let _ = stream.write_all(b"ok\n");
                let _ = stream.flush();
            }
            Err(err) if err.kind() == ErrorKind::WouldBlock => break,
            Err(_) => break,
        }
    }
    commands
}

fn disable_unit_without_stopping() {
    if !systemd_user_available() {
        return;
    }
    if is_service_enabled() {
        let _ = run_systemctl_user(&["disable", SERVICE_NAME]);
    }
}

fn enable_unit_without_restarting() {
    if !systemd_user_available() {
        return;
    }
    if !is_service_enabled() {
        let _ = run_systemctl_user(&["enable", SERVICE_NAME]);
    }
}

fn state_needs_background_locked(data_dir: &Path) -> bool {
    let state: PersistedState = storage::load_state(data_dir);
    storage::needs_background_service(&state)
}

/// Runs the headless `dusky_clock --daemon` event loop.
pub fn run_daemon(custom_data_dir: Option<&Path>) -> Result<(), String> {
    let data_dir = storage::resolve_data_dir(custom_data_dir);
    let manage_systemd = custom_data_dir.is_none();

    let lock_path = daemon_lock_path(custom_data_dir);
    let _daemon_lock = match DaemonInstanceGuard::acquire(&lock_path)? {
        Some(guard) => guard,
        None => return Ok(()),
    };

    let sig_pipe = SignalPipe::install()?;
    let sock_path = daemon_socket_path(custom_data_dir);
    let _ = fs::remove_file(&sock_path);
    let listener = UnixListener::bind(&sock_path)
        .map_err(|e| format!("Could not bind {}: {e}", sock_path.display()))?;
    listener
        .set_nonblocking(true)
        .map_err(|e| format!("Could not set nonblocking on daemon socket: {e}"))?;
    let _socket_guard = DaemonSocketGuard(sock_path);

    let timerfd = create_realtime_timerfd()?;
    let mut alerts = AlertManager::new();

    // Probe GUI lock strictly AFTER binding daemon socket so a concurrent GUI close
    // either delivers `gui-closed` to our socket or has already released `dusky_clock.lock`.
    let mut gui_parked = custom_data_dir.is_none() && is_gui_running();
    let mut need_eval = !gui_parked;

    loop {
        if sig_pipe.drain() {
            break;
        }

        if gui_parked {
            alerts.stop_all_sound();
            alerts.reap_notifications();
            if custom_data_dir.is_none() && !is_gui_running() {
                gui_parked = false;
                need_eval = true;
            } else {
                arm_timerfd_unix_ms(
                    timerfd.raw(),
                    Some(storage::current_unix_ms().saturating_add(GUI_PARKED_WATCHDOG_MS)),
                );
            }
        }

        if !gui_parked && need_eval {
            need_eval = false;
            if custom_data_dir.is_none() && is_gui_running() {
                gui_parked = true;
                alerts.stop_all_sound();
                arm_timerfd_unix_ms(
                    timerfd.raw(),
                    Some(storage::current_unix_ms().saturating_add(GUI_PARKED_WATCHDOG_MS)),
                );
            } else {
                match evaluate_state_once(&data_dir) {
                    Ok(outcome) => {
                        dispatch_daemon_alerts(&mut alerts, &outcome);

                        if !outcome.still_needed {
                            // Safe self-teardown: disable without --now, drain alerts, re-check under lock.
                            let mut aborted_teardown = false;

                            if manage_systemd {
                                let _svc_lock = acquire_service_lock();
                                if is_gui_running() || state_needs_background_locked(&data_dir) {
                                    aborted_teardown = true;
                                } else {
                                    disable_unit_without_stopping();
                                }
                            } else if state_needs_background_locked(&data_dir) {
                                aborted_teardown = true;
                            }

                            if aborted_teardown {
                                gui_parked = custom_data_dir.is_none() && is_gui_running();
                                need_eval = !gui_parked;
                                continue;
                            }

                            // Wait for in-flight one-shot chimes and notify-send children to finish
                            // while staying responsive to IPC and termination signals.
                            let drain_deadline = Instant::now() + DAEMON_DRAIN_TIMEOUT;
                            while alerts.has_pending_alerts() && Instant::now() < drain_deadline {
                                let mut drain_fds = [
                                    libc::pollfd {
                                        fd: listener.as_raw_fd(),
                                        events: libc::POLLIN,
                                        revents: 0,
                                    },
                                    libc::pollfd {
                                        fd: sig_pipe.raw_fd(),
                                        events: libc::POLLIN,
                                        revents: 0,
                                    },
                                ];
                                unsafe {
                                    let _ = libc::poll(
                                        drain_fds.as_mut_ptr(),
                                        drain_fds.len() as libc::nfds_t,
                                        50,
                                    );
                                }
                                if sig_pipe.drain() {
                                    alerts.shutdown();
                                    return Ok(());
                                }
                                if (drain_fds[0].revents & libc::POLLIN) != 0 {
                                    for cmd in poll_ipc_commands(&listener) {
                                        match cmd {
                                            DaemonCommand::GuiOpen => {
                                                alerts.stop_all_sound();
                                                gui_parked = true;
                                                aborted_teardown = true;
                                            }
                                            DaemonCommand::GuiClosed | DaemonCommand::Reload => {
                                                gui_parked = false;
                                                need_eval = true;
                                                aborted_teardown = true;
                                            }
                                        }
                                    }
                                    if aborted_teardown {
                                        break;
                                    }
                                }
                            }

                            if aborted_teardown {
                                if manage_systemd && state_needs_background_locked(&data_dir) {
                                    let _svc_lock = acquire_service_lock();
                                    enable_unit_without_restarting();
                                }
                                continue;
                            }

                            alerts.drain_and_shutdown(Duration::from_millis(250));

                            // Final verification under locks before exiting 0.
                            let still_idle = if manage_systemd {
                                let _svc_lock = acquire_service_lock();
                                let needed_now = state_needs_background_locked(&data_dir);
                                if needed_now {
                                    enable_unit_without_restarting();
                                }
                                !needed_now
                            } else {
                                !state_needs_background_locked(&data_dir)
                            };

                            if still_idle {
                                return Ok(());
                            } else {
                                need_eval = true;
                                continue;
                            }
                        }

                        arm_timerfd_unix_ms(timerfd.raw(), outcome.next_deadline_unix_ms);
                    }
                    Err(err) => {
                        eprintln!("Warning: daemon evaluation failed: {err}");
                        arm_timerfd_unix_ms(
                            timerfd.raw(),
                            Some(storage::current_unix_ms().saturating_add(5_000)),
                        );
                    }
                }
            }
        }

        let mut pollfds = [
            libc::pollfd {
                fd: listener.as_raw_fd(),
                events: libc::POLLIN,
                revents: 0,
            },
            libc::pollfd {
                fd: timerfd.raw(),
                events: libc::POLLIN,
                revents: 0,
            },
            libc::pollfd {
                fd: sig_pipe.raw_fd(),
                events: libc::POLLIN,
                revents: 0,
            },
        ];

        let rc = unsafe { libc::poll(pollfds.as_mut_ptr(), pollfds.len() as libc::nfds_t, -1) };
        if rc < 0 {
            let err = std::io::Error::last_os_error();
            if err.kind() == ErrorKind::Interrupted {
                continue;
            }
            return Err(format!("Daemon poll error: {err}"));
        }

        if (pollfds[2].revents & libc::POLLIN) != 0 && sig_pipe.drain() {
            break;
        }

        if (pollfds[1].revents & libc::POLLIN) != 0 {
            drain_timerfd(timerfd.raw());
            if !gui_parked {
                need_eval = true;
            }
        }

        if (pollfds[0].revents & libc::POLLIN) != 0 {
            for cmd in poll_ipc_commands(&listener) {
                match cmd {
                    DaemonCommand::GuiOpen => {
                        alerts.stop_all_sound();
                        gui_parked = true;
                        need_eval = false;
                    }
                    DaemonCommand::GuiClosed => {
                        // Briefly wait if the GUI is still tearing down its lock file.
                        if custom_data_dir.is_none() {
                            for _ in 0..15 {
                                if !is_gui_running() {
                                    break;
                                }
                                thread::sleep(Duration::from_millis(10));
                            }
                        }
                        gui_parked = custom_data_dir.is_none() && is_gui_running();
                        need_eval = !gui_parked;
                    }
                    DaemonCommand::Reload => {
                        if !gui_parked {
                            need_eval = true;
                        }
                    }
                }
            }
        }
    }

    alerts.shutdown();
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;

    fn temp_dir(label: &str) -> PathBuf {
        let dir = env::temp_dir().join(format!("dusky-clock-svc-{label}-{}", uuid::Uuid::new_v4()));
        fs::create_dir_all(&dir).unwrap();
        dir
    }

    #[test]
    fn embedded_service_unit_contains_required_directives() {
        assert!(SERVICE_UNIT_CONTENT.contains("Type=exec"));
        assert!(SERVICE_UNIT_CONTENT.contains("ExecStart=%h/.local/bin/dusky_clock --daemon"));
        assert!(SERVICE_UNIT_CONTENT.contains("Restart=on-failure"));
        assert!(SERVICE_UNIT_CONTENT.contains("RestartSec=3s"));
        assert!(SERVICE_UNIT_CONTENT.contains("TimeoutStopSec=5s"));
        assert!(
            SERVICE_UNIT_CONTENT
                .contains("After=graphical-session.target pipewire.service pipewire-pulse.service")
        );
        assert!(SERVICE_UNIT_CONTENT.contains("PartOf=graphical-session.target"));
        assert!(SERVICE_UNIT_CONTENT.contains("WantedBy=graphical-session.target"));
    }

    #[test]
    fn deploy_unit_file_is_atomic_and_idempotent() {
        let dir = temp_dir("deploy");
        let target = dir.join("systemd/user/dusky_clock.service");

        assert!(deploy_unit_file_to(&target).unwrap());
        assert_eq!(fs::read_to_string(&target).unwrap(), SERVICE_UNIT_CONTENT);

        // Second deploy is a no-op returning Ok(false).
        assert!(!deploy_unit_file_to(&target).unwrap());

        // Outdated unit content is atomically replaced and returns Ok(true).
        fs::write(&target, "[Unit]\nDescription=Old\n").unwrap();
        assert!(deploy_unit_file_to(&target).unwrap());
        assert_eq!(fs::read_to_string(&target).unwrap(), SERVICE_UNIT_CONTENT);

        let _ = fs::remove_dir_all(&dir);
    }

    #[test]
    fn parse_daemon_ipc_commands_round_trips() {
        for cmd in [
            DaemonCommand::GuiOpen,
            DaemonCommand::GuiClosed,
            DaemonCommand::Reload,
        ] {
            assert_eq!(DaemonCommand::parse(cmd.as_wire_line()), Some(cmd));
        }
        assert_eq!(DaemonCommand::parse("unknown\n"), None);
    }

    #[test]
    fn daemon_lock_and_socket_paths_isolate_custom_data_dir() {
        let dir = temp_dir("paths");
        let lock = daemon_lock_path(Some(&dir));
        let sock = daemon_socket_path(Some(&dir));
        assert!(lock.starts_with(&dir));
        assert!(sock.as_os_str().len() <= 104);
        assert_ne!(lock, daemon_lock_path(None));
        assert_ne!(sock, daemon_socket_path(None));
        let _ = fs::remove_dir_all(&dir);
    }

    #[test]
    fn timerfd_and_signal_pipe_smoke_test() {
        let tfd = create_realtime_timerfd().unwrap();
        arm_timerfd_unix_ms(tfd.raw(), Some(storage::current_unix_ms() + 60));
        thread::sleep(Duration::from_millis(80));
        drain_timerfd(tfd.raw());
        arm_timerfd_unix_ms(tfd.raw(), None);
    }

    #[test]
    fn daemon_exits_cleanly_immediately_when_isolated_state_is_idle() {
        let dir = temp_dir("idle-daemon");
        // With no active alarms or running timers, run_daemon exits Ok(()) immediately.
        assert!(run_daemon(Some(&dir)).is_ok());
        assert!(!daemon_socket_path(Some(&dir)).exists());
        let _ = fs::remove_dir_all(&dir);
    }
}
