//! Single-instance locking, Unix domain control socket IPC with synchronous
//! applied-before-ack semantics, serialized systemd client startup, and
//! pending-edit-safe `toggle`/`enable`/`disable` config transitions.

use crate::config::{
    Config, LoadJsonError, client_lock_path, control_socket_path, instance_lock_path,
    load_json_object, save_config_to,
};
use serde::{Deserialize, Serialize};
use std::fs::{self, File, OpenOptions};
use std::io::{BufRead, BufReader, ErrorKind, Read, Seek, SeekFrom, Write};
use std::os::fd::{AsFd, BorrowedFd, OwnedFd};
use std::os::unix::fs::MetadataExt;
use std::os::unix::net::{UnixListener, UnixStream};
use std::path::{Path, PathBuf};
use std::process::{Command, Stdio};
use std::thread;
use std::time::{Duration, Instant};

/// Canonical `systemd --user` service unit managed by shortcut commands.
pub const SERVICE_NAME: &str = "dusky_waves.service";

/// Maximum accepted IPC request line length in bytes.
pub const MAX_IPC_LINE_BYTES: usize = 4096;

/// Bounded per-operation read/write timeout on control socket connections.
pub const IPC_IO_TIMEOUT: Duration = Duration::from_millis(250);

/// Maximum time a shortcut client waits for a newly started daemon socket.
pub const CLIENT_CONNECT_TIMEOUT: Duration = Duration::from_secs(5);

const CLIENT_POLL_INTERVAL: Duration = Duration::from_millis(50);

/// Commands accepted over `$XDG_RUNTIME_DIR/dusky_waves.sock`.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum IpcCommand {
    Toggle,
    Overlay,
    Enable,
    Disable,
    Reload,
    Status,
}

impl IpcCommand {
    /// Parses a newline-terminated or plain UTF-8 command token.
    pub fn parse(raw: &str) -> Option<Self> {
        match raw.trim().to_ascii_lowercase().as_str() {
            "toggle" => Some(Self::Toggle),
            "overlay" => Some(Self::Overlay),
            "enable" => Some(Self::Enable),
            "disable" => Some(Self::Disable),
            "reload" => Some(Self::Reload),
            "status" => Some(Self::Status),
            _ => None,
        }
    }

    /// Canonical wire line including trailing newline.
    pub const fn as_wire_line(self) -> &'static str {
        match self {
            Self::Toggle => "toggle\n",
            Self::Overlay => "overlay\n",
            Self::Enable => "enable\n",
            Self::Disable => "disable\n",
            Self::Reload => "reload\n",
            Self::Status => "status\n",
        }
    }

    /// Returns `true` for shortcut commands that should start the user service if inactive.
    pub const fn auto_starts_service(self) -> bool {
        matches!(self, Self::Toggle | Self::Overlay | Self::Enable)
    }
}

/// Synchronous daemon response written only after the command has been applied.
#[derive(Debug, Clone, PartialEq, Eq)]
pub enum IpcResponse {
    Ok(Option<String>),
    Err(String),
}

impl IpcResponse {
    /// Convenience constructor for a plain acknowledgement (`ok\n`).
    pub const fn ok() -> Self {
        Self::Ok(None)
    }

    /// Convenience constructor for an acknowledgement carrying a single-line payload.
    pub fn ok_payload(payload: impl Into<String>) -> Self {
        Self::Ok(Some(sanitize_single_line(&payload.into())))
    }

    /// Convenience constructor for an error acknowledgement (`err <msg>\n`).
    pub fn err(msg: impl Into<String>) -> Self {
        Self::Err(sanitize_single_line(&msg.into()))
    }

    /// Formats the response as a single newline-terminated wire line.
    pub fn to_wire_line(&self) -> String {
        match self {
            Self::Ok(None) => "ok\n".to_string(),
            Self::Ok(Some(payload)) if payload.is_empty() => "ok\n".to_string(),
            Self::Ok(Some(payload)) => format!("ok {}\n", sanitize_single_line(payload)),
            Self::Err(msg) => format!("err {}\n", sanitize_single_line(msg)),
        }
    }

    /// Parses a wire response line returned by the daemon.
    pub fn parse_wire_line(line: &str) -> Result<Self, String> {
        let trimmed = line.trim_end_matches(['\r', '\n']);
        if trimmed == "ok" {
            return Ok(Self::Ok(None));
        }
        if let Some(rest) = trimmed.strip_prefix("ok ") {
            return Ok(Self::Ok(Some(rest.to_string())));
        }
        if let Some(rest) = trimmed.strip_prefix("err ") {
            return Ok(Self::Err(rest.to_string()));
        }
        if trimmed == "err" {
            return Ok(Self::Err("command failed".to_string()));
        }
        Err(format!("malformed daemon response: '{trimmed}'"))
    }
}

/// Runtime status snapshot returned as single-line JSON for `dusky_waves status`.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct StatusSnapshot {
    pub enabled: bool,
    pub overlay: bool,
    pub layer: String,
    pub style: String,
    pub position: String,
    pub bars: u32,
    pub fps: u32,
    pub renderer: String,
    pub gpu_adapter: Option<String>,
    pub outputs: Vec<String>,
    pub cava_running: bool,
}

/// Exclusive single-instance lock held for the lifetime of the daemon.
///
/// The lock file inode is intentionally never unlinked on drop to prevent split-lock races.
pub struct InstanceLock {
    _file: File,
}

impl InstanceLock {
    /// Attempts to acquire the default daemon lock (`$XDG_RUNTIME_DIR/dusky_waves.lock`).
    pub fn acquire_default() -> Result<Option<Self>, String> {
        Self::acquire(&instance_lock_path())
    }

    /// Attempts to acquire an exclusive non-blocking lock on `path`.
    /// Returns `Ok(None)` if another instance already holds the lock.
    pub fn acquire(path: &Path) -> Result<Option<Self>, String> {
        if let Some(parent) = path.parent() {
            fs::create_dir_all(parent)
                .map_err(|e| format!("Could not create {}: {e}", parent.display()))?;
        }
        let mut file = OpenOptions::new()
            .read(true)
            .write(true)
            .create(true)
            .truncate(false)
            .open(path)
            .map_err(|e| format!("Could not open lock file {}: {e}", path.display()))?;

        match file.try_lock() {
            Ok(()) => {
                let _ = file.set_len(0);
                let _ = file.seek(SeekFrom::Start(0));
                let _ = writeln!(file, "{}", std::process::id());
                let _ = file.flush();
                Ok(Some(Self { _file: file }))
            }
            Err(fs::TryLockError::WouldBlock) => Ok(None),
            Err(e) => Err(format!("Could not lock {}: {e}", path.display())),
        }
    }
}

/// Non-blocking Unix domain socket server owned by the daemon.
///
/// Unlinks its socket path on drop only if the filesystem inode still matches the bound socket.
pub struct IpcServer {
    listener: UnixListener,
    path: PathBuf,
    identity: Option<(u64, u64)>,
}

impl IpcServer {
    /// Binds the default daemon control socket (`$XDG_RUNTIME_DIR/dusky_waves.sock`).
    /// Must only be called while holding [`InstanceLock`].
    pub fn bind_default() -> Result<Self, String> {
        Self::bind(&control_socket_path())
    }

    /// Binds a non-blocking control socket at `path`, replacing any stale socket file first.
    pub fn bind(path: &Path) -> Result<Self, String> {
        if let Some(parent) = path.parent() {
            fs::create_dir_all(parent)
                .map_err(|e| format!("Could not create {}: {e}", parent.display()))?;
        }
        let _ = fs::remove_file(path);

        let listener = UnixListener::bind(path)
            .map_err(|e| format!("Could not bind control socket {}: {e}", path.display()))?;
        listener
            .set_nonblocking(true)
            .map_err(|e| format!("Could not set nonblocking on {}: {e}", path.display()))?;

        let identity = fs::symlink_metadata(path)
            .ok()
            .map(|meta| (meta.dev(), meta.ino()));

        Ok(Self {
            listener,
            path: path.to_path_buf(),
            identity,
        })
    }

    /// Duplicates the underlying listening descriptor for registration in `calloop::Generic`.
    pub fn try_clone_fd(&self) -> Result<OwnedFd, String> {
        self.listener
            .as_fd()
            .try_clone_to_owned()
            .map_err(|e| format!("Could not duplicate IPC socket fd: {e}"))
    }

    /// Accepts all queued client connections, parses each command with bounded I/O,
    /// invokes `handler` synchronously, and writes the applied-before-ack response.
    pub fn accept_pending<F>(&self, mut handler: F)
    where
        F: FnMut(IpcCommand) -> IpcResponse,
    {
        loop {
            match self.listener.accept() {
                Ok((stream, _addr)) => {
                    handle_client_stream(stream, &mut handler);
                }
                Err(err) if err.kind() == ErrorKind::WouldBlock => break,
                Err(err) if err.kind() == ErrorKind::Interrupted => continue,
                Err(err) => {
                    eprintln!("IPC accept error: {err}");
                    break;
                }
            }
        }
    }
}

impl AsFd for IpcServer {
    fn as_fd(&self) -> BorrowedFd<'_> {
        self.listener.as_fd()
    }
}

impl Drop for IpcServer {
    fn drop(&mut self) {
        if let Some((dev, ino)) = self.identity
            && let Ok(meta) = fs::symlink_metadata(&self.path)
            && (meta.dev(), meta.ino()) == (dev, ino)
        {
            let _ = fs::remove_file(&self.path);
        }
    }
}

fn handle_client_stream<F>(stream: UnixStream, handler: &mut F)
where
    F: FnMut(IpcCommand) -> IpcResponse,
{
    let _ = stream.set_nonblocking(false);
    let _ = stream.set_read_timeout(Some(IPC_IO_TIMEOUT));
    let _ = stream.set_write_timeout(Some(IPC_IO_TIMEOUT));

    let response = match read_bounded_line(&stream, MAX_IPC_LINE_BYTES) {
        Ok(BoundedLine::Line(line)) => match IpcCommand::parse(&line) {
            Some(cmd) => handler(cmd),
            None => IpcResponse::err(format!("unknown command '{}'", line.trim())),
        },
        Ok(BoundedLine::TooLong) => IpcResponse::err("command exceeds 4096 byte limit"),
        Ok(BoundedLine::Empty) => return,
        Err(err) => IpcResponse::err(format!("read failed: {err}")),
    };

    let wire = response.to_wire_line();
    let mut writer = &stream;
    let _ = writer.write_all(wire.as_bytes());
    let _ = writer.flush();
}

enum BoundedLine {
    Line(String),
    TooLong,
    Empty,
}

fn read_bounded_line(stream: &UnixStream, max_bytes: usize) -> std::io::Result<BoundedLine> {
    let mut reader = BufReader::new(stream.take((max_bytes + 1) as u64));
    let mut line = String::new();
    let n = reader.read_line(&mut line)?;
    if n == 0 {
        return Ok(BoundedLine::Empty);
    }
    if n > max_bytes || (n == max_bytes && !line.ends_with('\n')) {
        return Ok(BoundedLine::TooLong);
    }
    Ok(BoundedLine::Line(line))
}

/// Outcome of resolving a `toggle`, `enable`, or `disable` command against the latest
/// on-disk `config.json` so un-debounced external edits are never clobbered.
#[derive(Debug, Clone, PartialEq)]
pub struct EnabledTransition {
    pub new_config: Config,
    pub runtime_changed: bool,
    pub save_warning: Option<String>,
}

/// Re-reads `config_path` before applying `target` (`None` = toggle, `Some(b)` = explicit state),
/// persists atomically when the disk state changed (refusing to overwrite malformed JSON),
/// and reports whether the in-memory daemon config changed.
pub fn resolve_enabled_command(
    config_path: &Path,
    in_memory: &Config,
    target: Option<bool>,
) -> EnabledTransition {
    let (current_disk, disk_unreadable) = match load_json_object(config_path) {
        Ok(map) => (Config::from_map(&map), false),
        Err(LoadJsonError::NotFound) => (in_memory.clone(), false),
        Err(LoadJsonError::Invalid(_)) => (in_memory.clone(), true),
    };

    let mut new_config = current_disk.clone();
    new_config.enabled = match target {
        Some(explicit) => explicit,
        None => !current_disk.enabled,
    };
    new_config.normalize();

    let mut save_warning = None;
    if new_config != current_disk {
        if let Err(err) = save_config_to(config_path, &new_config) {
            save_warning = Some(err);
        }
    } else if disk_unreadable {
        save_warning = Some(format!(
            "Configuration file {} is unreadable; retained in-memory state",
            config_path.display()
        ));
    }

    let runtime_changed = new_config != *in_memory;
    EnabledTransition {
        new_config,
        runtime_changed,
        save_warning,
    }
}

/// Abstraction over `systemctl --user` lifecycle control for testability.
pub trait ServiceController {
    fn is_active(&self) -> bool;
    fn start(&self) -> Result<(), String>;
}

/// Production `systemctl --user` controller for `dusky_waves.service`.
pub struct SystemdUserController;

impl ServiceController for SystemdUserController {
    fn is_active(&self) -> bool {
        Command::new("systemctl")
            .args(["--user", "is-active", "--quiet", SERVICE_NAME])
            .stdin(Stdio::null())
            .stdout(Stdio::null())
            .stderr(Stdio::null())
            .status()
            .is_ok_and(|status| status.success())
    }

    fn start(&self) -> Result<(), String> {
        let _ = Command::new("systemctl")
            .args(["--user", "reset-failed", SERVICE_NAME])
            .stdin(Stdio::null())
            .stdout(Stdio::null())
            .stderr(Stdio::null())
            .status();

        let output = Command::new("systemctl")
            .args(["--user", "start", SERVICE_NAME])
            .stdin(Stdio::null())
            .stdout(Stdio::piped())
            .stderr(Stdio::piped())
            .output()
            .map_err(|e| format!("Failed invoking systemctl --user: {e}"))?;

        if output.status.success() {
            Ok(())
        } else {
            let stderr = String::from_utf8_lossy(&output.stderr);
            Err(format!(
                "systemctl --user start {SERVICE_NAME} failed: {}",
                stderr.trim()
            ))
        }
    }
}

/// Dispatches a CLI control command using the default runtime socket, client lock, and systemd controller.
pub fn dispatch_client_command(cmd: IpcCommand) -> Result<IpcResponse, String> {
    dispatch_client_command_with(
        cmd,
        &control_socket_path(),
        &client_lock_path(),
        CLIENT_CONNECT_TIMEOUT,
        &SystemdUserController,
    )
}

/// Dispatches a control command with injectable socket, lock path, timeout, and service controller.
///
/// Shortcut commands (`toggle`, `overlay`, `enable`) first attempt a direct control-socket
/// send to avoid lockfile contention and `systemctl --user` fork/exec latency when the daemon
/// is already running. If the socket is unavailable, they serialize on `client_lock_path`,
/// start the user service if inactive (translating `toggle` -> idempotent `enable`), and retry
/// until the daemon socket accepts and acknowledges the applied command.
pub fn dispatch_client_command_with<S: ServiceController>(
    cmd: IpcCommand,
    sock_path: &Path,
    client_lock: &Path,
    connect_timeout: Duration,
    service: &S,
) -> Result<IpcResponse, String> {
    if !cmd.auto_starts_service() {
        return match send_command_once(sock_path, cmd) {
            Ok(resp) => Ok(resp),
            Err(ClientSendError::Unavailable(err)) => Err(format!(
                "dusky_waves daemon is not running ({}: {err})",
                sock_path.display()
            )),
            Err(ClientSendError::Failed(err)) => Err(err),
        };
    }

    // Fast path: talk straight to the live daemon socket with zero systemd/lock overhead.
    match send_command_once(sock_path, cmd) {
        Ok(resp) => return Ok(resp),
        Err(ClientSendError::Failed(err)) => return Err(err),
        Err(ClientSendError::Unavailable(_)) => {}
    }

    if let Some(parent) = client_lock.parent() {
        fs::create_dir_all(parent)
            .map_err(|e| format!("Could not create {}: {e}", parent.display()))?;
    }
    let lock_file = OpenOptions::new()
        .read(true)
        .write(true)
        .create(true)
        .truncate(false)
        .open(client_lock)
        .map_err(|e| format!("Could not open client lock {}: {e}", client_lock.display()))?;
    lock_file
        .lock()
        .map_err(|e| format!("Could not lock {}: {e}", client_lock.display()))?;

    let mut wire_cmd = cmd;
    if !service.is_active() {
        service.start()?;
        if wire_cmd == IpcCommand::Toggle {
            wire_cmd = IpcCommand::Enable;
        }
    }

    let deadline = Instant::now() + connect_timeout;
    loop {
        match send_command_once(sock_path, wire_cmd) {
            Ok(resp) => return Ok(resp),
            Err(ClientSendError::Unavailable(err)) => {
                if Instant::now() >= deadline {
                    return Err(format!(
                        "Timed out waiting for dusky_waves control socket {}: {err}",
                        sock_path.display()
                    ));
                }
                thread::sleep(CLIENT_POLL_INTERVAL);
            }
            Err(ClientSendError::Failed(err)) => return Err(err),
        }
    }
}

#[derive(Debug)]
enum ClientSendError {
    Unavailable(std::io::Error),
    Failed(String),
}

fn send_command_once(sock_path: &Path, cmd: IpcCommand) -> Result<IpcResponse, ClientSendError> {
    let mut stream = UnixStream::connect(sock_path).map_err(|err| {
        if matches!(
            err.kind(),
            ErrorKind::NotFound
                | ErrorKind::ConnectionRefused
                | ErrorKind::Interrupted
                | ErrorKind::WouldBlock
        ) {
            ClientSendError::Unavailable(err)
        } else {
            ClientSendError::Failed(format!(
                "Could not connect to {}: {err}",
                sock_path.display()
            ))
        }
    })?;

    let _ = stream.set_write_timeout(Some(IPC_IO_TIMEOUT));
    let _ = stream.set_read_timeout(Some(IPC_IO_TIMEOUT));

    stream
        .write_all(cmd.as_wire_line().as_bytes())
        .map_err(|e| ClientSendError::Failed(format!("IPC write failed: {e}")))?;
    stream
        .flush()
        .map_err(|e| ClientSendError::Failed(format!("IPC flush failed: {e}")))?;

    match read_bounded_line(&stream, MAX_IPC_LINE_BYTES) {
        Ok(BoundedLine::Line(line)) => {
            IpcResponse::parse_wire_line(&line).map_err(ClientSendError::Failed)
        }
        Ok(BoundedLine::TooLong) => Err(ClientSendError::Failed(
            "Daemon response exceeded 4096 bytes".to_string(),
        )),
        Ok(BoundedLine::Empty) => Err(ClientSendError::Failed(
            "Daemon closed IPC socket without acknowledging command".to_string(),
        )),
        Err(e) => Err(ClientSendError::Failed(format!("IPC read failed: {e}"))),
    }
}

fn sanitize_single_line(raw: &str) -> String {
    raw.chars()
        .map(|c| match c {
            '\r' | '\n' | '\0' => ' ',
            other => other,
        })
        .collect::<String>()
        .trim()
        .to_string()
}

#[cfg(test)]
#[allow(clippy::field_reassign_with_default)]
mod tests {
    use super::*;
    use std::env;
    use std::sync::atomic::{AtomicBool, AtomicUsize, Ordering};
    use std::sync::{Arc, Mutex};

    static DIR_SEQ: AtomicUsize = AtomicUsize::new(0);

    fn temp_dir(label: &str) -> PathBuf {
        let id = DIR_SEQ.fetch_add(1, Ordering::Relaxed);
        let dir = env::temp_dir().join(format!(
            "dusky-waves-ipc-{label}-{}-{id}",
            std::process::id()
        ));
        let _ = fs::remove_dir_all(&dir);
        fs::create_dir_all(&dir).unwrap();
        dir
    }

    struct FakeService {
        active: AtomicBool,
        starts: AtomicUsize,
        on_start: Option<Box<dyn Fn() + Send + Sync>>,
    }

    impl ServiceController for FakeService {
        fn is_active(&self) -> bool {
            self.active.load(Ordering::SeqCst)
        }

        fn start(&self) -> Result<(), String> {
            self.starts.fetch_add(1, Ordering::SeqCst);
            self.active.store(true, Ordering::SeqCst);
            if let Some(hook) = &self.on_start {
                hook();
            }
            Ok(())
        }
    }

    #[test]
    fn command_and_response_wire_round_trip() {
        for (raw, expected) in [
            ("toggle\n", Some(IpcCommand::Toggle)),
            (" OVERLAY \r\n", Some(IpcCommand::Overlay)),
            ("enable", Some(IpcCommand::Enable)),
            ("disable", Some(IpcCommand::Disable)),
            ("reload", Some(IpcCommand::Reload)),
            ("status", Some(IpcCommand::Status)),
            ("bogus", None),
            ("", None),
        ] {
            assert_eq!(IpcCommand::parse(raw), expected);
        }

        assert_eq!(
            IpcResponse::parse_wire_line(&IpcResponse::ok().to_wire_line()).unwrap(),
            IpcResponse::ok()
        );
        let payload = IpcResponse::ok_payload("{\"enabled\":true}");
        assert_eq!(
            IpcResponse::parse_wire_line(&payload.to_wire_line()).unwrap(),
            payload
        );
        let err = IpcResponse::err("line1\nline2");
        assert_eq!(err.to_wire_line(), "err line1 line2\n");
        assert_eq!(
            IpcResponse::parse_wire_line(&err.to_wire_line()).unwrap(),
            IpcResponse::Err("line1 line2".into())
        );
    }

    #[test]
    fn unix_socket_applies_before_ack_rejects_oversized_and_cleans_up() {
        let dir = temp_dir("server");
        let sock = dir.join("dusky_waves.sock");
        let server = IpcServer::bind(&sock).unwrap();
        assert!(sock.exists());

        let applied = Arc::new(AtomicBool::new(false));
        let applied_srv = Arc::clone(&applied);
        let sock_cli = sock.clone();

        let client = thread::spawn(move || {
            let resp = send_command_once(&sock_cli, IpcCommand::Status).unwrap();
            assert!(applied.load(Ordering::SeqCst));
            let IpcResponse::Ok(Some(json)) = resp else {
                panic!("expected status payload, got {resp:?}");
            };
            let snap: StatusSnapshot = serde_json::from_str(&json).unwrap();
            assert_eq!(snap.style, "bars");
            assert_eq!(snap.layer, "bottom");

            // Oversized line must be rejected with bounded error.
            let mut raw = UnixStream::connect(&sock_cli).unwrap();
            raw.set_read_timeout(Some(IPC_IO_TIMEOUT)).unwrap();
            let oversized = vec![b'a'; MAX_IPC_LINE_BYTES + 64];
            raw.write_all(&oversized).unwrap();
            raw.write_all(b"\n").unwrap();
            let mut reply = String::new();
            BufReader::new(raw).read_line(&mut reply).unwrap();
            assert!(reply.starts_with("err "));
        });

        let deadline = Instant::now() + Duration::from_secs(2);
        let mut handled = 0usize;
        while handled < 1 && Instant::now() < deadline {
            server.accept_pending(|cmd| {
                assert_eq!(cmd, IpcCommand::Status);
                applied_srv.store(true, Ordering::SeqCst);
                handled += 1;
                let snap = StatusSnapshot {
                    enabled: true,
                    overlay: false,
                    layer: "bottom".into(),
                    style: "bars".into(),
                    position: "top".into(),
                    bars: 72,
                    fps: 60,
                    renderer: "gpu".into(),
                    gpu_adapter: Some("Intel Iris Xe".into()),
                    outputs: vec!["DP-1".into()],
                    cava_running: true,
                };
                IpcResponse::ok_payload(serde_json::to_string(&snap).unwrap())
            });
            thread::sleep(Duration::from_millis(5));
        }

        // Handle the oversized client connection too.
        let deadline2 = Instant::now() + Duration::from_secs(2);
        while !client.is_finished() && Instant::now() < deadline2 {
            server.accept_pending(|_| IpcResponse::ok());
            thread::sleep(Duration::from_millis(5));
        }
        client.join().unwrap();

        drop(server);
        assert!(!sock.exists());
        let _ = fs::remove_dir_all(&dir);
    }

    #[test]
    fn client_dispatch_starts_service_with_idempotent_enable_and_preserves_overlay() {
        let dir = temp_dir("dispatch");
        let sock = dir.join("dusky_waves.sock");
        let lock = dir.join("client.lock");
        let received = Arc::new(Mutex::new(Vec::<IpcCommand>::new()));

        // Case 1: Inactive service + Toggle -> starts service and sends Enable.
        let srv_holder = Arc::new(Mutex::new(None::<IpcServer>));
        let srv_start = Arc::clone(&srv_holder);
        let sock_start = sock.clone();
        let fake = FakeService {
            active: AtomicBool::new(false),
            starts: AtomicUsize::new(0),
            on_start: Some(Box::new(move || {
                *srv_start.lock().unwrap() = Some(IpcServer::bind(&sock_start).unwrap());
            })),
        };

        let srv_poll = Arc::clone(&srv_holder);
        let rec_poll = Arc::clone(&received);
        let stop_poll = Arc::new(AtomicBool::new(false));
        let stop_flag = Arc::clone(&stop_poll);
        let poller = thread::spawn(move || {
            while !stop_flag.load(Ordering::Relaxed) {
                if let Some(ref server) = *srv_poll.lock().unwrap() {
                    server.accept_pending(|cmd| {
                        rec_poll.lock().unwrap().push(cmd);
                        IpcResponse::ok()
                    });
                }
                thread::sleep(Duration::from_millis(5));
            }
        });

        let r1 = dispatch_client_command_with(
            IpcCommand::Toggle,
            &sock,
            &lock,
            Duration::from_secs(2),
            &fake,
        )
        .unwrap();
        assert_eq!(r1, IpcResponse::ok());
        assert_eq!(fake.starts.load(Ordering::SeqCst), 1);

        // Case 2: Now active + Toggle -> fast-path direct socket send without restarting.
        let r2 = dispatch_client_command_with(
            IpcCommand::Toggle,
            &sock,
            &lock,
            Duration::from_secs(2),
            &fake,
        )
        .unwrap();
        assert_eq!(r2, IpcResponse::ok());
        assert_eq!(fake.starts.load(Ordering::SeqCst), 1);

        // Case 3: Stopped daemon (no socket) + Overlay -> starts service and sends Overlay (not Enable).
        drop(srv_holder.lock().unwrap().take());
        fake.active.store(false, Ordering::SeqCst);
        let r3 = dispatch_client_command_with(
            IpcCommand::Overlay,
            &sock,
            &lock,
            Duration::from_secs(2),
            &fake,
        )
        .unwrap();
        assert_eq!(r3, IpcResponse::ok());
        assert_eq!(fake.starts.load(Ordering::SeqCst), 2);

        stop_poll.store(true, Ordering::Relaxed);
        poller.join().unwrap();

        assert_eq!(
            *received.lock().unwrap(),
            vec![IpcCommand::Enable, IpcCommand::Toggle, IpcCommand::Overlay]
        );

        // Case 4: Stale socket with no listener fails within bounded timeout without unlinking.
        drop(srv_holder.lock().unwrap().take());
        let stale_sock = dir.join("stale.sock");
        let stale_listener = UnixListener::bind(&stale_sock).unwrap();
        drop(stale_listener); // leaves stale socket inode on disk
        assert!(stale_sock.exists());

        let active_fake = FakeService {
            active: AtomicBool::new(true),
            starts: AtomicUsize::new(0),
            on_start: None,
        };
        let err = dispatch_client_command_with(
            IpcCommand::Toggle,
            &stale_sock,
            &lock,
            Duration::from_millis(120),
            &active_fake,
        )
        .unwrap_err();
        assert!(err.contains("Timed out"));
        assert!(stale_sock.exists());

        // Case 5: Disable/Status on inactive daemon fails immediately without starting service.
        let inactive_fake = FakeService {
            active: AtomicBool::new(false),
            starts: AtomicUsize::new(0),
            on_start: None,
        };
        assert!(
            dispatch_client_command_with(
                IpcCommand::Status,
                &stale_sock,
                &lock,
                Duration::from_millis(120),
                &inactive_fake,
            )
            .is_err()
        );
        assert_eq!(inactive_fake.starts.load(Ordering::SeqCst), 0);

        let _ = fs::remove_dir_all(&dir);
    }

    #[test]
    fn resolve_enabled_preserves_pending_external_edits_and_refuses_malformed() {
        let dir = temp_dir("resolve");
        let cfg_path = dir.join("config.json");

        let mut in_mem = Config::default();
        in_mem.enabled = false;
        fs::write(
            &cfg_path,
            r#"{"enabled":false,"gain":3.0,"bars":16,"ext":"keep"}"#,
        )
        .unwrap();

        let res = resolve_enabled_command(&cfg_path, &in_mem, None);
        assert!(res.runtime_changed);
        assert!(res.save_warning.is_none());
        assert!(res.new_config.enabled);
        assert_eq!(res.new_config.gain, 3.0);
        assert_eq!(res.new_config.bars, 16);

        let saved = load_json_object(&cfg_path).unwrap();
        assert_eq!(saved.get("enabled"), Some(&serde_json::Value::Bool(true)));
        assert_eq!(saved.get("ext"), Some(&serde_json::Value::from("keep")));

        // Pending external edit disagrees with memory; command returns to memory state -> must still persist!
        let mut mem_enabled = res.new_config.clone();
        mem_enabled.enabled = true;
        let mut flipped = mem_enabled.to_map();
        flipped.insert("enabled".into(), serde_json::Value::Bool(false));
        crate::config::atomic_write_json(&cfg_path, &flipped).unwrap();

        let res2 = resolve_enabled_command(&cfg_path, &mem_enabled, Some(true));
        assert!(!res2.runtime_changed);
        assert!(res2.save_warning.is_none());
        assert_eq!(
            load_json_object(&cfg_path).unwrap().get("enabled"),
            Some(&serde_json::Value::Bool(true))
        );

        // Malformed config on disk must never be clobbered.
        fs::write(&cfg_path, "{broken").unwrap();
        let res3 = resolve_enabled_command(&cfg_path, &mem_enabled, Some(false));
        assert!(res3.save_warning.is_some());
        assert_eq!(fs::read_to_string(&cfg_path).unwrap(), "{broken");

        let _ = fs::remove_dir_all(&dir);
    }

    #[test]
    fn instance_lock_excludes_second_acquire_and_preserves_inode() {
        let dir = temp_dir("lock");
        let lock_path = dir.join("dusky_waves.lock");

        let first = InstanceLock::acquire(&lock_path).unwrap().unwrap();
        let ino = fs::metadata(&lock_path).unwrap().ino();
        assert!(InstanceLock::acquire(&lock_path).unwrap().is_none());

        drop(first);
        assert_eq!(fs::metadata(&lock_path).unwrap().ino(), ino);
        assert!(InstanceLock::acquire(&lock_path).unwrap().is_some());

        let _ = fs::remove_dir_all(&dir);
    }
}
