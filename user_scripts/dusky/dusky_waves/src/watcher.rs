//! Linux `inotify` directory watcher for live config and Matugen palette reloads,
//! supporting atomic rename saves, missing-directory retry, and burst debouncing.

use crate::config::{config_dir, config_file};
use crate::theme::matugen_generated_dir;
use std::ffi::CString;
use std::io::ErrorKind;
use std::mem;
use std::os::fd::{AsFd, AsRawFd, BorrowedFd, FromRawFd, OwnedFd};
use std::os::unix::ffi::OsStrExt;
use std::path::{Path, PathBuf};
use std::ptr;
use std::time::{Duration, Instant};

/// Quiet window before applying filesystem change bursts.
pub const RELOAD_DEBOUNCE: Duration = Duration::from_millis(120);

/// Retry cadence when the Matugen generated directory does not exist yet.
pub const MISSING_DIR_RETRY: Duration = Duration::from_secs(2);

const WATCH_MASK: u32 = libc::IN_CLOSE_WRITE
    | libc::IN_MOVED_TO
    | libc::IN_CREATE
    | libc::IN_DELETE_SELF
    | libc::IN_MOVE_SELF;

const COLOR_FILENAMES: &[&str] = &[
    "dusky_waves_colors.json",
    "dusky_visualizer_colors.json",
    "dusky.json",
];

/// Summary of events drained from the `inotify` descriptor.
#[derive(Debug, Default, Clone, Copy, PartialEq, Eq)]
pub struct WatchEvents {
    pub config_changed: bool,
    pub colors_changed: bool,
    pub watches_invalidated: bool,
}

impl WatchEvents {
    /// Returns `true` if either config or color files changed.
    pub const fn any_reload(self) -> bool {
        self.config_changed || self.colors_changed
    }
}

/// Outcome of attempting to install missing directory watches.
#[derive(Debug, Default, Clone, Copy, PartialEq, Eq)]
pub struct WatchEnsureResult {
    /// `true` if at least one directory still does not exist and needs retry.
    pub needs_retry: bool,
    /// `true` if the config directory watch was newly attached on this call.
    pub config_dir_appeared: bool,
    /// `true` if the Matugen directory watch was newly attached on this call.
    pub colors_dir_appeared: bool,
}

/// Watched targets and active `inotify` descriptors for config and Matugen directories.
pub struct DirWatcher {
    fd: OwnedFd,
    config_dir: PathBuf,
    config_filename: String,
    colors_dir: PathBuf,
    config_wd: Option<i32>,
    colors_wd: Option<i32>,
}

impl DirWatcher {
    /// Creates a watcher targeting the canonical XDG config and Matugen generated directories.
    pub fn new_default() -> Result<Self, String> {
        let filename = config_file()
            .file_name()
            .and_then(|s| s.to_str())
            .unwrap_or("config.json")
            .to_string();
        Self::new(config_dir(), filename, matugen_generated_dir())
    }

    /// Creates a watcher for explicit config and Matugen directories.
    pub fn new(
        config_dir: PathBuf,
        config_filename: String,
        colors_dir: PathBuf,
    ) -> Result<Self, String> {
        let raw_fd = unsafe { libc::inotify_init1(libc::IN_NONBLOCK | libc::IN_CLOEXEC) };
        if raw_fd < 0 {
            return Err(format!(
                "inotify_init1 failed: {}",
                std::io::Error::last_os_error()
            ));
        }
        let fd = unsafe { OwnedFd::from_raw_fd(raw_fd) };
        Ok(Self {
            fd,
            config_dir,
            config_filename,
            colors_dir,
            config_wd: None,
            colors_wd: None,
        })
    }

    /// Duplicates the `inotify` descriptor for `calloop::generic::Generic` registration.
    pub fn try_clone_fd(&self) -> Result<OwnedFd, String> {
        self.fd
            .as_fd()
            .try_clone_to_owned()
            .map_err(|e| format!("Could not duplicate inotify fd: {e}"))
    }

    /// Attempts to install watches for any missing directories without failing when absent.
    pub fn ensure_watches(&mut self) -> WatchEnsureResult {
        let mut result = WatchEnsureResult::default();

        if self.config_wd.is_none()
            && self.config_dir.is_dir()
            && let Some(wd) = add_dir_watch(self.fd.as_raw_fd(), &self.config_dir)
        {
            self.config_wd = Some(wd);
            result.config_dir_appeared = true;
        }

        if self.colors_wd.is_none()
            && self.colors_dir.is_dir()
            && let Some(wd) = add_dir_watch(self.fd.as_raw_fd(), &self.colors_dir)
        {
            self.colors_wd = Some(wd);
            result.colors_dir_appeared = true;
        }

        result.needs_retry = self.config_wd.is_none() || self.colors_wd.is_none();
        result
    }

    /// Drains all queued non-blocking `inotify` events and classifies relevant file updates.
    pub fn poll_events(&mut self) -> WatchEvents {
        #[repr(C, align(8))]
        struct AlignedBuf([u8; 4096]);

        let mut buf = AlignedBuf([0u8; 4096]);
        let mut events = WatchEvents::default();
        let header_size = mem::size_of::<libc::inotify_event>();

        loop {
            let n =
                unsafe { libc::read(self.fd.as_raw_fd(), buf.0.as_mut_ptr().cast(), buf.0.len()) };
            if n <= 0 {
                if n < 0 {
                    let err = std::io::Error::last_os_error();
                    if err.kind() == ErrorKind::Interrupted {
                        continue;
                    }
                    if err.kind() != ErrorKind::WouldBlock {
                        eprintln!("inotify read error: {err}");
                    }
                }
                break;
            }

            let total = n as usize;
            let mut offset = 0usize;
            while offset.saturating_add(header_size) <= total {
                let ev: libc::inotify_event =
                    unsafe { ptr::read_unaligned(buf.0.as_ptr().add(offset).cast()) };
                let name_start = offset + header_size;
                let name_len = ev.len as usize;
                let Some(next_offset) = name_start.checked_add(name_len) else {
                    break;
                };
                if next_offset > total {
                    break;
                }

                let name = extract_event_name(&buf.0[name_start..next_offset]);
                self.classify_event(ev.wd, ev.mask, name, &mut events);
                offset = next_offset;
            }
        }

        events
    }

    fn classify_event(&mut self, wd: i32, mask: u32, name: Option<&str>, out: &mut WatchEvents) {
        if (mask & libc::IN_Q_OVERFLOW) != 0 {
            out.config_changed = true;
            out.colors_changed = true;
            return;
        }

        let dir_gone = (mask & (libc::IN_DELETE_SELF | libc::IN_MOVE_SELF | libc::IN_IGNORED)) != 0;
        let mut removed_wd = false;

        if self.config_wd == Some(wd) {
            if dir_gone {
                if (mask & libc::IN_IGNORED) == 0 && !removed_wd {
                    unsafe {
                        let _ = libc::inotify_rm_watch(self.fd.as_raw_fd(), wd);
                    }
                    removed_wd = true;
                }
                self.config_wd = None;
                out.watches_invalidated = true;
            } else if name == Some(self.config_filename.as_str()) {
                out.config_changed = true;
            }
        }

        if self.colors_wd == Some(wd) {
            if dir_gone {
                if (mask & libc::IN_IGNORED) == 0 && !removed_wd {
                    unsafe {
                        let _ = libc::inotify_rm_watch(self.fd.as_raw_fd(), wd);
                    }
                }
                self.colors_wd = None;
                out.watches_invalidated = true;
            } else if let Some(fname) = name
                && COLOR_FILENAMES.contains(&fname)
            {
                out.colors_changed = true;
            }
        }
    }
}

impl AsFd for DirWatcher {
    fn as_fd(&self) -> BorrowedFd<'_> {
        self.fd.as_fd()
    }
}

/// Pending reload flags returned once a debounce window completes.
#[derive(Debug, Default, Clone, Copy, PartialEq, Eq)]
pub struct PendingReload {
    pub config: bool,
    pub colors: bool,
}

/// Coalesces rapid filesystem events into a single reload after [`RELOAD_DEBOUNCE`].
#[derive(Debug, Clone)]
pub struct ReloadDebouncer {
    window: Duration,
    pending: PendingReload,
    deadline: Option<Instant>,
}

impl ReloadDebouncer {
    /// Creates a debouncer with the standard 120 ms quiet window.
    pub const fn new() -> Self {
        Self::with_window(RELOAD_DEBOUNCE)
    }

    /// Creates a debouncer with a custom quiet window.
    pub const fn with_window(window: Duration) -> Self {
        Self {
            window,
            pending: PendingReload {
                config: false,
                colors: false,
            },
            deadline: None,
        }
    }

    /// Records new file change flags and returns the delay until the debounce deadline.
    pub fn record(&mut self, config: bool, colors: bool, now: Instant) -> Option<Duration> {
        if !config && !colors {
            return None;
        }
        self.pending.config |= config;
        self.pending.colors |= colors;
        self.deadline = Some(now + self.window);
        Some(self.window)
    }

    /// Consumes and returns pending reload flags once `now >= deadline`.
    pub fn take_if_due(&mut self, now: Instant) -> Option<PendingReload> {
        let deadline = self.deadline?;
        if now < deadline {
            return None;
        }
        self.deadline = None;
        let out = self.pending;
        self.pending = PendingReload::default();
        Some(out)
    }

    /// Clears any pending debounce timer (used on immediate `SIGUSR1` or IPC `reload`).
    pub fn clear(&mut self) {
        self.deadline = None;
        self.pending = PendingReload::default();
    }

    /// Returns the remaining duration until the active deadline, if any.
    pub fn remaining(&self, now: Instant) -> Option<Duration> {
        self.deadline.map(|d| d.saturating_duration_since(now))
    }
}

impl Default for ReloadDebouncer {
    fn default() -> Self {
        Self::new()
    }
}

fn add_dir_watch(inotify_fd: i32, dir: &Path) -> Option<i32> {
    let c_path = CString::new(dir.as_os_str().as_bytes()).ok()?;
    let wd = unsafe { libc::inotify_add_watch(inotify_fd, c_path.as_ptr(), WATCH_MASK) };
    if wd < 0 { None } else { Some(wd) }
}

fn extract_event_name(raw: &[u8]) -> Option<&str> {
    if raw.is_empty() {
        return None;
    }
    let end = raw.iter().position(|&b| b == 0).unwrap_or(raw.len());
    if end == 0 {
        return None;
    }
    std::str::from_utf8(&raw[..end]).ok()
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::env;
    use std::fs;
    use std::sync::atomic::{AtomicUsize, Ordering};

    static DIR_SEQ: AtomicUsize = AtomicUsize::new(0);

    fn temp_dir(label: &str) -> PathBuf {
        let id = DIR_SEQ.fetch_add(1, Ordering::Relaxed);
        let dir = env::temp_dir().join(format!(
            "dusky-waves-watch-{label}-{}-{id}",
            std::process::id()
        ));
        let _ = fs::remove_dir_all(&dir);
        fs::create_dir_all(&dir).unwrap();
        dir
    }

    #[test]
    fn inotify_detects_atomic_rename_and_ignores_unrelated_files() {
        let root = temp_dir("atomic");
        let cfg_dir = root.join("waves");
        let colors_dir = root.join("matugen");
        fs::create_dir_all(&cfg_dir).unwrap();
        fs::create_dir_all(&colors_dir).unwrap();

        let mut watcher =
            DirWatcher::new(cfg_dir.clone(), "config.json".into(), colors_dir.clone()).unwrap();
        let ensured = watcher.ensure_watches();
        assert!(!ensured.needs_retry);
        assert!(ensured.config_dir_appeared && ensured.colors_dir_appeared);

        // Unrelated file write must not trigger reload.
        fs::write(cfg_dir.join("notes.txt"), "ignore").unwrap();
        assert!(!watcher.poll_events().any_reload());

        // Atomic write + rename onto config.json triggers config_changed.
        let tmp = cfg_dir.join(".config.json.tmp");
        fs::write(&tmp, "{}").unwrap();
        fs::rename(&tmp, cfg_dir.join("config.json")).unwrap();
        let ev = watcher.poll_events();
        assert!(ev.config_changed);
        assert!(!ev.colors_changed);

        let _ = fs::remove_dir_all(&root);
    }

    #[test]
    fn inotify_retries_missing_matugen_dir_and_detects_color_updates() {
        let root = temp_dir("missing-colors");
        let cfg_dir = root.join("waves");
        let colors_dir = root.join("matugen/generated");
        fs::create_dir_all(&cfg_dir).unwrap();

        let mut watcher =
            DirWatcher::new(cfg_dir.clone(), "config.json".into(), colors_dir.clone()).unwrap();
        let e1 = watcher.ensure_watches();
        assert!(e1.needs_retry);
        assert!(e1.config_dir_appeared);
        assert!(!e1.colors_dir_appeared);

        fs::create_dir_all(&colors_dir).unwrap();
        let e2 = watcher.ensure_watches();
        assert!(!e2.needs_retry);
        assert!(!e2.config_dir_appeared);
        assert!(e2.colors_dir_appeared);

        fs::write(
            colors_dir.join("dusky_visualizer_colors.json"),
            r##"{"c1":"#112233"}"##,
        )
        .unwrap();
        let ev1 = watcher.poll_events();
        assert!(ev1.colors_changed && !ev1.config_changed);

        fs::write(
            colors_dir.join("dusky_waves_colors.json"),
            r##"{"c1":"#445566"}"##,
        )
        .unwrap();
        let ev2 = watcher.poll_events();
        assert!(ev2.colors_changed);

        let _ = fs::remove_dir_all(&root);
    }

    #[test]
    fn inotify_invalidates_removed_directory_and_reattaches() {
        let root = temp_dir("reattach");
        let cfg_dir = root.join("waves");
        let colors_dir = root.join("matugen");
        fs::create_dir_all(&cfg_dir).unwrap();
        fs::create_dir_all(&colors_dir).unwrap();

        let mut watcher =
            DirWatcher::new(cfg_dir.clone(), "config.json".into(), colors_dir.clone()).unwrap();
        assert!(!watcher.ensure_watches().needs_retry);

        fs::remove_dir_all(&colors_dir).unwrap();
        let ev = watcher.poll_events();
        assert!(ev.watches_invalidated);

        // Missing now -> needs retry.
        assert!(watcher.ensure_watches().needs_retry);

        // Recreated -> reattaches cleanly and reports events again.
        fs::create_dir_all(&colors_dir).unwrap();
        let reattached = watcher.ensure_watches();
        assert!(!reattached.needs_retry && reattached.colors_dir_appeared);

        fs::write(colors_dir.join("dusky.json"), "{}").unwrap();
        assert!(watcher.poll_events().colors_changed);

        let _ = fs::remove_dir_all(&root);
    }

    #[test]
    fn debouncer_coalesces_bursts_and_fires_after_window() {
        let mut debouncer = ReloadDebouncer::with_window(Duration::from_millis(120));
        let t0 = Instant::now();

        assert!(debouncer.record(true, false, t0).is_some());
        assert!(
            debouncer
                .take_if_due(t0 + Duration::from_millis(60))
                .is_none()
        );

        // Second event extends the quiet window and merges flags.
        assert!(
            debouncer
                .record(false, true, t0 + Duration::from_millis(80))
                .is_some()
        );
        assert!(
            debouncer
                .take_if_due(t0 + Duration::from_millis(150))
                .is_none()
        );

        let due = debouncer
            .take_if_due(t0 + Duration::from_millis(200))
            .unwrap();
        assert_eq!(
            due,
            PendingReload {
                config: true,
                colors: true
            }
        );
        assert!(
            debouncer
                .take_if_due(t0 + Duration::from_millis(300))
                .is_none()
        );
    }
}
