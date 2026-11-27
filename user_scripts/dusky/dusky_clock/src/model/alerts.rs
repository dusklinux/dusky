//! Desktop notifications (`notify-send`) and leak-free audio alerts
//! (`pw-play` / `paplay` / `canberra-gtk-play`).
//!
//! Spawns a single lazy `clock-audio` worker thread on first sound playback
//! that exclusively owns and reaps every audio child process, so clicking
//! Dismiss/Snooze never blocks the UI thread and never leaks zombies, while
//! daemon self-teardown can gracefully drain in-flight one-shot chimes.

use std::env;
use std::os::unix::fs::PermissionsExt;
use std::path::{Path, PathBuf};
use std::process::{Child, Command, Stdio};
use std::sync::atomic::{AtomicBool, AtomicUsize, Ordering};
use std::sync::{Arc, OnceLock, mpsc};
use std::thread::{self, JoinHandle};
use std::time::{Duration, Instant};

const ALARM_SOUND_CANDIDATES: &[&str] = &[
    "/usr/share/sounds/freedesktop/stereo/alarm-clock-elapsed.oga",
    "/usr/share/sounds/freedesktop/stereo/bell.oga",
];

const TIMER_SOUND_CANDIDATES: &[&str] = &[
    "/usr/share/sounds/freedesktop/stereo/complete.oga",
    "/usr/share/sounds/freedesktop/stereo/alarm-clock-elapsed.oga",
    "/usr/share/sounds/freedesktop/stereo/bell.oga",
];

const AUDIO_POLL_INTERVAL: Duration = Duration::from_millis(25);
const ALARM_LOOP_GAP: Duration = Duration::from_millis(350);

#[derive(Debug, Clone, PartialEq, Eq)]
enum AudioBackendKind {
    PwPlay,
    Paplay,
    CanberraGtkPlay,
}

#[derive(Debug, Clone, PartialEq, Eq)]
struct AudioPlayer {
    kind: AudioBackendKind,
    binary: PathBuf,
}

enum AudioCmd {
    StartAlarmLoop(PathBuf),
    StopAlarmLoop,
    PlayOneShot(PathBuf),
    StopAll,
    DrainAndShutdown(Instant),
    Shutdown,
}

struct AudioWorker {
    tx: mpsc::Sender<AudioCmd>,
    handle: Option<JoinHandle<()>>,
    pending_cmds: Arc<AtomicUsize>,
    audio_active: Arc<AtomicBool>,
}

impl AudioWorker {
    fn spawn(player: AudioPlayer) -> Option<Self> {
        let (tx, rx) = mpsc::channel();
        let pending_cmds = Arc::new(AtomicUsize::new(0));
        let audio_active = Arc::new(AtomicBool::new(false));
        let worker_pending = Arc::clone(&pending_cmds);
        let worker_active = Arc::clone(&audio_active);

        let handle = thread::Builder::new()
            .name("clock-audio".into())
            .spawn(move || run_audio_worker(player, rx, worker_pending, worker_active))
            .ok()?;

        Some(Self {
            tx,
            handle: Some(handle),
            pending_cmds,
            audio_active,
        })
    }

    fn send(&self, cmd: AudioCmd) {
        let counts_as_pending =
            matches!(cmd, AudioCmd::StartAlarmLoop(_) | AudioCmd::PlayOneShot(_));
        if counts_as_pending {
            self.pending_cmds.fetch_add(1, Ordering::AcqRel);
        }
        if self.tx.send(cmd).is_err() && counts_as_pending {
            self.pending_cmds.fetch_sub(1, Ordering::AcqRel);
        }
    }

    fn is_busy(&self) -> bool {
        self.pending_cmds.load(Ordering::Acquire) > 0 || self.audio_active.load(Ordering::Acquire)
    }

    fn drain_and_shutdown(&mut self, deadline: Instant) {
        let _ = self.tx.send(AudioCmd::DrainAndShutdown(deadline));
        if let Some(handle) = self.handle.take() {
            let _ = handle.join();
        }
    }

    fn shutdown(&mut self) {
        let _ = self.tx.send(AudioCmd::Shutdown);
        if let Some(handle) = self.handle.take() {
            let _ = handle.join();
        }
    }
}

pub struct AlertManager {
    worker: Option<AudioWorker>,
    notify_children: Vec<Child>,
}

impl Default for AlertManager {
    fn default() -> Self {
        Self::new()
    }
}

impl AlertManager {
    /// Constructs a zero-overhead manager; the audio worker thread is only
    /// created lazily when sound playback is actually requested.
    pub fn new() -> Self {
        Self {
            worker: None,
            notify_children: Vec::new(),
        }
    }

    pub fn notify_alarm(&mut self, title: &str, body: &str, play_sound: bool) {
        self.spawn_notification("critical", title, body);
        if play_sound {
            self.ensure_alarm_sound_loop();
        }
    }

    /// Idempotently ensures the alarm audio loop is playing (used for ringing handoff).
    pub fn ensure_alarm_sound_loop(&mut self) {
        if let Some(sound) = resolve_first_existing_sound(ALARM_SOUND_CANDIDATES)
            && let Some(worker) = self.ensure_audio_worker()
        {
            worker.send(AudioCmd::StartAlarmLoop(sound));
        }
    }

    pub fn notify_timer_complete(&mut self, title: &str, body: &str, play_sound: bool) {
        self.spawn_notification("normal", title, body);
        if play_sound
            && let Some(sound) = resolve_first_existing_sound(TIMER_SOUND_CANDIDATES)
            && let Some(worker) = self.ensure_audio_worker()
        {
            worker.send(AudioCmd::PlayOneShot(sound));
        }
    }

    /// Plays a single non-looping alarm preview chime; returns `true` if queued.
    pub fn preview_alarm_sound(&mut self) -> bool {
        self.preview_sound_from_candidates(ALARM_SOUND_CANDIDATES)
    }

    fn preview_sound_from_candidates(&mut self, candidates: &[&str]) -> bool {
        let Some(sound) = resolve_first_existing_sound(candidates) else {
            return false;
        };
        let Some(worker) = self.ensure_audio_worker() else {
            return false;
        };
        worker.send(AudioCmd::PlayOneShot(sound));
        true
    }

    pub fn stop_alarm_sound(&mut self) {
        if let Some(worker) = &self.worker {
            worker.send(AudioCmd::StopAlarmLoop);
        }
    }

    pub fn stop_all_sound(&mut self) {
        if let Some(worker) = &self.worker {
            worker.send(AudioCmd::StopAll);
        }
    }

    /// Reaps any completed `notify-send` children without blocking the UI thread.
    pub fn reap_notifications(&mut self) {
        self.notify_children
            .retain_mut(|child| matches!(child.try_wait(), Ok(None)));
    }

    /// Returns `true` if any `notify-send` child or audio playback is still in flight.
    pub fn has_pending_alerts(&mut self) -> bool {
        self.reap_notifications();
        !self.notify_children.is_empty() || self.worker.as_ref().is_some_and(AudioWorker::is_busy)
    }

    /// Gracefully drains any in-flight one-shot audio chimes and notification children
    /// up to `timeout` before shutting down the worker (prevents cutting off timer chimes
    /// during daemon self-teardown).
    pub fn drain_and_shutdown(&mut self, timeout: Duration) {
        let deadline = Instant::now() + timeout;

        if let Some(mut worker) = self.worker.take() {
            worker.drain_and_shutdown(deadline);
        }

        loop {
            self.reap_notifications();
            if self.notify_children.is_empty() || Instant::now() >= deadline {
                break;
            }
            let remaining = deadline.saturating_duration_since(Instant::now());
            thread::sleep(remaining.min(AUDIO_POLL_INTERVAL));
        }
        self.reap_notifications();
    }

    pub fn shutdown(&mut self) {
        if let Some(mut worker) = self.worker.take() {
            worker.shutdown();
        }
        self.reap_notifications();
    }

    fn ensure_audio_worker(&mut self) -> Option<&AudioWorker> {
        if self.worker.is_none() {
            let player = discover_audio_player()?.clone();
            self.worker = AudioWorker::spawn(player);
        }
        self.worker.as_ref()
    }

    fn spawn_notification(&mut self, urgency: &str, summary: &str, body: &str) {
        self.reap_notifications();
        let Some(notify_bin) = discover_notify_send() else {
            return;
        };

        let mut cmd = Command::new(notify_bin);
        crate::gpu::inherit_session_environment(&mut cmd);
        cmd.args([
            "--app-name=Dusky Clock",
            "--icon=org.gnome.clocks",
            "--urgency",
            urgency,
            "--",
            summary,
            body,
        ])
        .stdin(Stdio::null())
        .stdout(Stdio::null())
        .stderr(Stdio::null());

        if let Ok(child) = cmd.spawn() {
            self.notify_children.push(child);
        }
    }
}

impl Drop for AlertManager {
    fn drop(&mut self) {
        self.shutdown();
    }
}

fn kill_and_reap(child_slot: &mut Option<Child>) {
    if let Some(mut child) = child_slot.take() {
        let _ = child.kill();
        let _ = child.wait();
    }
}

fn build_audio_command(player: &AudioPlayer, sound_path: &Path) -> Command {
    let mut cmd = Command::new(&player.binary);
    crate::gpu::inherit_session_environment(&mut cmd);
    match player.kind {
        AudioBackendKind::PwPlay | AudioBackendKind::Paplay => {
            cmd.arg(sound_path);
        }
        AudioBackendKind::CanberraGtkPlay => {
            cmd.arg("-f").arg(sound_path);
        }
    }
    cmd.stdin(Stdio::null())
        .stdout(Stdio::null())
        .stderr(Stdio::null());
    cmd
}

fn run_audio_worker(
    player: AudioPlayer,
    rx: mpsc::Receiver<AudioCmd>,
    pending_cmds: Arc<AtomicUsize>,
    audio_active: Arc<AtomicBool>,
) {
    let mut looping_sound: Option<PathBuf> = None;
    let mut active_child: Option<Child> = None;
    let mut next_loop_at: Option<Instant> = None;

    loop {
        audio_active.store(
            active_child.is_some() || looping_sound.is_some(),
            Ordering::Release,
        );

        let cmd_result = if active_child.is_none() && looping_sound.is_none() {
            rx.recv().map_err(|_| mpsc::RecvTimeoutError::Disconnected)
        } else {
            rx.recv_timeout(AUDIO_POLL_INTERVAL)
        };

        match cmd_result {
            Ok(AudioCmd::StartAlarmLoop(path)) => {
                let already_same_loop = looping_sound.as_deref() == Some(path.as_path());
                looping_sound = Some(path.clone());
                next_loop_at = None;
                if !already_same_loop || active_child.is_none() {
                    kill_and_reap(&mut active_child);
                    match build_audio_command(&player, &path).spawn() {
                        Ok(child) => active_child = Some(child),
                        Err(_) => looping_sound = None,
                    }
                }
                audio_active.store(
                    active_child.is_some() || looping_sound.is_some(),
                    Ordering::Release,
                );
                pending_cmds.fetch_sub(1, Ordering::AcqRel);
            }
            Ok(AudioCmd::StopAlarmLoop) => {
                looping_sound = None;
                next_loop_at = None;
                kill_and_reap(&mut active_child);
            }
            Ok(AudioCmd::PlayOneShot(path)) => {
                // Active alarm loop takes priority over a timer completion or preview chime.
                if looping_sound.is_none() {
                    kill_and_reap(&mut active_child);
                    if let Ok(child) = build_audio_command(&player, &path).spawn() {
                        active_child = Some(child);
                    }
                }
                audio_active.store(
                    active_child.is_some() || looping_sound.is_some(),
                    Ordering::Release,
                );
                pending_cmds.fetch_sub(1, Ordering::AcqRel);
            }
            Ok(AudioCmd::StopAll) => {
                looping_sound = None;
                next_loop_at = None;
                kill_and_reap(&mut active_child);
            }
            Ok(AudioCmd::DrainAndShutdown(deadline)) => {
                looping_sound = None;
                next_loop_at = None;
                while let Some(child) = active_child.as_mut() {
                    match child.try_wait() {
                        Ok(Some(_)) | Err(_) => {
                            active_child = None;
                            break;
                        }
                        Ok(None) => {
                            if Instant::now() >= deadline {
                                kill_and_reap(&mut active_child);
                                break;
                            }
                            let remaining = deadline.saturating_duration_since(Instant::now());
                            thread::sleep(remaining.min(AUDIO_POLL_INTERVAL));
                        }
                    }
                }
                audio_active.store(false, Ordering::Release);
                break;
            }
            Ok(AudioCmd::Shutdown) | Err(mpsc::RecvTimeoutError::Disconnected) => {
                kill_and_reap(&mut active_child);
                audio_active.store(false, Ordering::Release);
                break;
            }
            Err(mpsc::RecvTimeoutError::Timeout) => {}
        }

        if let Some(child) = active_child.as_mut() {
            match child.try_wait() {
                Ok(Some(_)) | Err(_) => {
                    active_child = None;
                    if looping_sound.is_some() {
                        next_loop_at = Some(Instant::now() + ALARM_LOOP_GAP);
                    }
                }
                Ok(None) => {}
            }
        }

        if active_child.is_none()
            && let (Some(path), Some(due)) = (&looping_sound, next_loop_at)
            && Instant::now() >= due
        {
            next_loop_at = None;
            match build_audio_command(&player, path).spawn() {
                Ok(child) => active_child = Some(child),
                Err(_) => looping_sound = None,
            }
        }
    }
}

fn is_executable_file(path: &Path) -> bool {
    path.metadata()
        .is_ok_and(|meta| meta.is_file() && (meta.permissions().mode() & 0o111 != 0))
}

fn find_executable_in_paths<'a>(
    name: &str,
    paths: impl IntoIterator<Item = &'a Path>,
) -> Option<PathBuf> {
    for dir in paths {
        let candidate = dir.join(name);
        if is_executable_file(&candidate) {
            return Some(candidate);
        }
    }
    None
}

fn find_in_path(name: &str) -> Option<PathBuf> {
    let path_var = env::var_os("PATH")?;
    let dirs: Vec<PathBuf> = env::split_paths(&path_var).collect();
    find_executable_in_paths(name, dirs.iter().map(PathBuf::as_path))
}

fn discover_audio_player() -> Option<&'static AudioPlayer> {
    static PLAYER: OnceLock<Option<AudioPlayer>> = OnceLock::new();
    PLAYER
        .get_or_init(|| {
            for (name, kind) in [
                ("pw-play", AudioBackendKind::PwPlay),
                ("paplay", AudioBackendKind::Paplay),
                ("canberra-gtk-play", AudioBackendKind::CanberraGtkPlay),
            ] {
                if let Some(binary) = find_in_path(name) {
                    return Some(AudioPlayer { kind, binary });
                }
            }
            None
        })
        .as_ref()
}

fn discover_notify_send() -> Option<&'static Path> {
    static NOTIFY_SEND: OnceLock<Option<PathBuf>> = OnceLock::new();
    NOTIFY_SEND
        .get_or_init(|| find_in_path("notify-send"))
        .as_deref()
}

fn resolve_first_existing_sound(candidates: &[&str]) -> Option<PathBuf> {
    candidates
        .iter()
        .map(PathBuf::from)
        .find(|path| path.is_file())
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::fs;

    #[test]
    fn executable_discovery_finds_only_executable_files() {
        let root = env::temp_dir().join(format!("dusky-clock-alerts-{}", uuid::Uuid::new_v4()));
        fs::create_dir_all(&root).unwrap();

        let non_exec = root.join("plain");
        fs::write(&non_exec, "hi").unwrap();
        fs::set_permissions(&non_exec, fs::Permissions::from_mode(0o644)).unwrap();

        let exec = root.join("pw-play");
        fs::write(&exec, "#!/bin/sh\n").unwrap();
        fs::set_permissions(&exec, fs::Permissions::from_mode(0o755)).unwrap();

        assert_eq!(find_executable_in_paths("plain", [root.as_path()]), None);
        assert_eq!(
            find_executable_in_paths("pw-play", [root.as_path()]),
            Some(exec)
        );

        let _ = fs::remove_dir_all(&root);
    }

    #[test]
    fn audio_command_matches_backend_cli_conventions() {
        let sound = Path::new("/usr/share/sounds/freedesktop/stereo/bell.oga");

        let pw = build_audio_command(
            &AudioPlayer {
                kind: AudioBackendKind::PwPlay,
                binary: PathBuf::from("/usr/bin/pw-play"),
            },
            sound,
        );
        let pw_args: Vec<_> = pw
            .get_args()
            .map(|a| a.to_string_lossy().into_owned())
            .collect();
        assert_eq!(pw_args, vec![sound.to_string_lossy()]);

        let canberra = build_audio_command(
            &AudioPlayer {
                kind: AudioBackendKind::CanberraGtkPlay,
                binary: PathBuf::from("/usr/bin/canberra-gtk-play"),
            },
            sound,
        );
        let canberra_args: Vec<_> = canberra
            .get_args()
            .map(|a| a.to_string_lossy().into_owned())
            .collect();
        assert_eq!(canberra_args, vec!["-f", &sound.to_string_lossy()]);
    }

    #[test]
    fn alert_manager_starts_lazily_and_shuts_down_cleanly() {
        let mut alerts = AlertManager::new();
        assert!(alerts.worker.is_none());
        assert!(!alerts.has_pending_alerts());
        alerts.stop_alarm_sound();
        alerts.stop_all_sound();
        alerts.reap_notifications();
        alerts.shutdown();
        assert!(alerts.worker.is_none());
    }

    #[test]
    fn preview_alarm_sound_handles_missing_candidates_and_mock_worker_playback() {
        let root = env::temp_dir().join(format!("dusky-clock-preview-{}", uuid::Uuid::new_v4()));
        fs::create_dir_all(&root).unwrap();

        let missing = root.join("missing.oga");
        let missing_str = missing.to_string_lossy().into_owned();
        let mut alerts = AlertManager::new();
        assert!(!alerts.preview_sound_from_candidates(&[missing_str.as_str()]));
        assert!(alerts.worker.is_none());

        // Exercise one-shot preview execution through a silent mock player script.
        let marker = root.join("played.txt");
        let sound_file = root.join("chime.oga");
        fs::write(&sound_file, b"mock-audio").unwrap();

        let mock_player = root.join("mock-play");
        fs::write(
            &mock_player,
            format!("#!/bin/sh\nprintf '%s' \"$1\" > \"{}\"\n", marker.display()),
        )
        .unwrap();
        fs::set_permissions(&mock_player, fs::Permissions::from_mode(0o755)).unwrap();

        alerts.worker = AudioWorker::spawn(AudioPlayer {
            kind: AudioBackendKind::PwPlay,
            binary: mock_player,
        });
        let sound_str = sound_file.to_string_lossy().into_owned();
        assert!(alerts.preview_sound_from_candidates(&[sound_str.as_str()]));

        // Wait briefly for the silent mock player to write its argument marker.
        for _ in 0..40 {
            if marker.is_file() {
                break;
            }
            thread::sleep(Duration::from_millis(10));
        }
        assert_eq!(fs::read_to_string(&marker).unwrap_or_default(), sound_str);

        alerts.shutdown();
        assert!(alerts.worker.is_none());
        let _ = fs::remove_dir_all(&root);
    }

    #[test]
    fn drain_and_shutdown_waits_for_in_flight_one_shot_audio_instead_of_killing_it() {
        let root = env::temp_dir().join(format!("dusky-clock-drain-{}", uuid::Uuid::new_v4()));
        fs::create_dir_all(&root).unwrap();

        let marker = root.join("finished.txt");
        let sound_file = root.join("complete.oga");
        fs::write(&sound_file, b"mock-chime").unwrap();

        let mock_player = root.join("slow-play");
        fs::write(
            &mock_player,
            format!(
                "#!/bin/sh\nsleep 0.12\nprintf 'done' > \"{}\"\n",
                marker.display()
            ),
        )
        .unwrap();
        fs::set_permissions(&mock_player, fs::Permissions::from_mode(0o755)).unwrap();

        let mut alerts = AlertManager::new();
        alerts.worker = AudioWorker::spawn(AudioPlayer {
            kind: AudioBackendKind::PwPlay,
            binary: mock_player,
        });

        let sound_str = sound_file.to_string_lossy().into_owned();
        assert!(alerts.preview_sound_from_candidates(&[sound_str.as_str()]));
        assert!(alerts.has_pending_alerts());

        // Drain gracefully allows the 120ms one-shot player to complete naturally.
        alerts.drain_and_shutdown(Duration::from_secs(2));
        assert!(alerts.worker.is_none());
        assert_eq!(fs::read_to_string(&marker).unwrap_or_default(), "done");

        let _ = fs::remove_dir_all(&root);
    }
}
