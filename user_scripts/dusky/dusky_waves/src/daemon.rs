//! Single-threaded `calloop` daemon orchestrating Wayland layer-shell rendering,
//! Cava 16-bit PipeWire audio ingestion, Unix-socket IPC, Linux `inotify` reloads,
//! `timerfd` pacing/backoff, and `signalfd` lifecycle signals.
//!
//! Startup & shutdown ordering invariant:
//! 1. Acquire exclusive `InstanceLock` (`$XDG_RUNTIME_DIR/dusky_waves.lock`, inode retained).
//! 2. Connect Wayland (pure single-threaded Unix socket + one-shot `zwp_linux_dmabuf_v1`
//!    feedback discovery of the compositor's primary GPU `dev_t`).
//! 3. Pin compositor GPU drivers strictly on the main thread (`gpu::optimize_environment`).
//! 4. Bind `IpcServer` (`$XDG_RUNTIME_DIR/dusky_waves.sock`, safely replacing any stale socket
//!    because this process holds `InstanceLock`).
//! 5. Bootstrap config/colors, register `calloop` sources, reconcile surfaces, and start Cava.
//! 6. On shutdown: stop & reap Cava -> unregister/close all `calloop` sources -> tear down
//!    Wayland/GPU surfaces strictly before closing display -> unlink owned IPC socket ->
//!    release `InstanceLock` last.

use crate::audio::{AudioReadEvent, AudioStartError, CavaManager, reap_exited_children};
use crate::config::{
    Config, DEFAULT_LAYER_NAMESPACE, LoadJsonError, config_file, load_json_object,
    load_or_bootstrap_config,
};
use crate::dsp::DspState;
use crate::gpu;
use crate::ipc::{
    InstanceLock, IpcCommand, IpcResponse, IpcServer, StatusSnapshot, resolve_enabled_command,
};
use crate::theme::ThemeLoader;
use crate::watcher::{DirWatcher, MISSING_DIR_RETRY, ReloadDebouncer};
use crate::wayland::{WaylandEvents, WaylandManager};
use calloop::generic::Generic;
use calloop::{EventLoop, Interest, LoopHandle, LoopSignal, Mode, PostAction, RegistrationToken};
use std::io::ErrorKind;
use std::mem;
use std::os::fd::{AsFd, AsRawFd, FromRawFd, OwnedFd};
use std::path::PathBuf;
use std::ptr;
use std::time::{Duration, Instant};

/// Upper bound on VSync phase tolerance so early compositor `frame_done` callbacks
/// present immediately instead of missing the repaint deadline via a short `timerfd` defer.
const MAX_VSYNC_PHASE_TOLERANCE: Duration = Duration::from_micros(1_500);

/// Runtime configuration options passed from CLI parsing into [`Daemon`].
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct DaemonOptions {
    /// Wayland `zwlr_layer_shell_v1` namespace (default `"dusky-waves"`).
    pub namespace: String,
    /// Whether to push `dusky_waves_blur` layer rules over Hyprland IPC.
    pub apply_hyprland_rules: bool,
}

impl Default for DaemonOptions {
    fn default() -> Self {
        Self {
            namespace: DEFAULT_LAYER_NAMESPACE.to_string(),
            apply_hyprland_rules: true,
        }
    }
}

/// Non-blocking Linux `CLOCK_MONOTONIC` `timerfd` wrapper shared with `calloop`.
struct TimerFd {
    fd: OwnedFd,
}

impl TimerFd {
    fn new() -> Result<Self, String> {
        let raw = unsafe {
            libc::timerfd_create(
                libc::CLOCK_MONOTONIC,
                libc::TFD_NONBLOCK | libc::TFD_CLOEXEC,
            )
        };
        if raw < 0 {
            return Err(format!(
                "timerfd_create failed: {}",
                std::io::Error::last_os_error()
            ));
        }
        // SAFETY: `raw` is a newly created valid owned file descriptor.
        Ok(Self {
            fd: unsafe { OwnedFd::from_raw_fd(raw) },
        })
    }

    fn try_clone_fd(&self) -> Result<OwnedFd, String> {
        self.fd
            .as_fd()
            .try_clone_to_owned()
            .map_err(|e| format!("Failed duplicating timerfd: {e}"))
    }

    fn arm_oneshot(&self, delay: Duration) {
        let safe_delay = if delay.is_zero() {
            Duration::from_nanos(1)
        } else {
            delay
        };
        let mut spec: libc::itimerspec = unsafe { mem::zeroed() };
        spec.it_value.tv_sec = safe_delay.as_secs().min(i64::MAX as u64) as libc::time_t;
        spec.it_value.tv_nsec = safe_delay.subsec_nanos() as libc::c_long;
        unsafe {
            let _ = libc::timerfd_settime(self.fd.as_raw_fd(), 0, &spec, ptr::null_mut());
        }
    }

    fn disarm(&self) {
        let spec: libc::itimerspec = unsafe { mem::zeroed() };
        unsafe {
            let _ = libc::timerfd_settime(self.fd.as_raw_fd(), 0, &spec, ptr::null_mut());
        }
    }

    fn drain(&self) -> u64 {
        let mut total = 0u64;
        let mut expirations = 0u64;
        loop {
            let n = unsafe {
                libc::read(
                    self.fd.as_raw_fd(),
                    (&mut expirations as *mut u64).cast(),
                    mem::size_of::<u64>(),
                )
            };
            if n == mem::size_of::<u64>() as isize {
                total = total.saturating_add(expirations);
            } else if n < 0 {
                let err = std::io::Error::last_os_error();
                if err.kind() == ErrorKind::Interrupted {
                    continue;
                }
                break;
            } else {
                break;
            }
        }
        total
    }
}

/// Signals observed during a single `signalfd` drain cycle.
#[derive(Debug, Default, Clone, Copy, PartialEq, Eq)]
struct SignalBatch {
    quit: bool,
    reload: bool,
    child_exited: bool,
}

/// Non-blocking Linux `signalfd` handling `SIGINT`, `SIGTERM`, `SIGHUP`, `SIGUSR1`, and `SIGCHLD`.
struct SignalFd {
    fd: OwnedFd,
    previous_mask: libc::sigset_t,
}

impl SignalFd {
    fn install() -> Result<Self, String> {
        let mut mask: libc::sigset_t = unsafe { mem::zeroed() };
        let mut previous_mask: libc::sigset_t = unsafe { mem::zeroed() };
        unsafe {
            libc::sigemptyset(&mut mask);
            libc::sigaddset(&mut mask, libc::SIGTERM);
            libc::sigaddset(&mut mask, libc::SIGINT);
            libc::sigaddset(&mut mask, libc::SIGHUP);
            libc::sigaddset(&mut mask, libc::SIGUSR1);
            libc::sigaddset(&mut mask, libc::SIGCHLD);

            if libc::sigprocmask(libc::SIG_BLOCK, &mask, &mut previous_mask) != 0 {
                return Err(format!(
                    "sigprocmask(SIG_BLOCK) failed: {}",
                    std::io::Error::last_os_error()
                ));
            }
        }

        let raw = unsafe { libc::signalfd(-1, &mask, libc::SFD_NONBLOCK | libc::SFD_CLOEXEC) };
        if raw < 0 {
            let err = std::io::Error::last_os_error();
            unsafe {
                let _ = libc::sigprocmask(libc::SIG_SETMASK, &previous_mask, ptr::null_mut());
            }
            return Err(format!("signalfd creation failed: {err}"));
        }

        // SAFETY: `raw` is a newly created owned signalfd descriptor.
        Ok(Self {
            fd: unsafe { OwnedFd::from_raw_fd(raw) },
            previous_mask,
        })
    }

    fn try_clone_fd(&self) -> Result<OwnedFd, String> {
        self.fd
            .as_fd()
            .try_clone_to_owned()
            .map_err(|e| format!("Failed duplicating signalfd: {e}"))
    }

    fn drain(&self) -> SignalBatch {
        let mut batch = SignalBatch::default();
        let mut info: libc::signalfd_siginfo = unsafe { mem::zeroed() };
        let size = mem::size_of::<libc::signalfd_siginfo>();

        loop {
            let n = unsafe {
                libc::read(
                    self.fd.as_raw_fd(),
                    (&mut info as *mut libc::signalfd_siginfo).cast::<libc::c_void>(),
                    size,
                )
            };
            if n == size as isize {
                match info.ssi_signo as libc::c_int {
                    libc::SIGTERM | libc::SIGINT => batch.quit = true,
                    libc::SIGHUP | libc::SIGUSR1 => batch.reload = true,
                    libc::SIGCHLD => batch.child_exited = true,
                    _ => {}
                }
            } else if n < 0 {
                let err = std::io::Error::last_os_error();
                if err.kind() == ErrorKind::Interrupted {
                    continue;
                }
                break;
            } else {
                break;
            }
        }

        batch
    }
}

impl Drop for SignalFd {
    fn drop(&mut self) {
        unsafe {
            let _ = libc::sigprocmask(libc::SIG_SETMASK, &self.previous_mask, ptr::null_mut());
        }
    }
}

/// Active daemon state mutated strictly from the single-threaded `calloop` loop.
struct DaemonState {
    config_path: PathBuf,
    config: Config,
    theme: ThemeLoader,
    dsp: DspState,
    cava: CavaManager,
    wayland: WaylandManager,
    ipc_server: Option<IpcServer>,
    watcher: DirWatcher,
    debouncer: ReloadDebouncer,
    signal_fd: SignalFd,

    frame_timer: TimerFd,
    cava_backoff_timer: TimerFd,
    debounce_timer: TimerFd,
    watch_retry_timer: TimerFd,

    loop_handle: LoopHandle<'static, Self>,
    loop_signal: LoopSignal,

    wayland_token: Option<RegistrationToken>,
    ipc_token: Option<RegistrationToken>,
    watcher_token: Option<RegistrationToken>,
    signal_token: Option<RegistrationToken>,
    frame_timer_token: Option<RegistrationToken>,
    cava_backoff_token: Option<RegistrationToken>,
    debounce_timer_token: Option<RegistrationToken>,
    watch_retry_token: Option<RegistrationToken>,
    cava_pipe_token: Option<RegistrationToken>,

    overlay: bool,
    last_dsp_time: Option<Instant>,
    dsp_force_step: bool,
    frame_timer_armed: bool,
    shutting_down: bool,
}

impl DaemonState {
    fn register_static_sources(
        &mut self,
        wayland_reg: crate::wayland::WaylandRegistration,
    ) -> Result<(), String> {
        let wl_token = wayland_reg.register(
            &self.loop_handle,
            |state: &mut Self| &mut state.wayland,
            |state: &mut Self, events| state.on_wayland_events(events),
        )?;
        self.wayland_token = Some(wl_token);

        if let Some(ref server) = self.ipc_server {
            let ipc_fd = server.try_clone_fd()?;
            let token = self
                .loop_handle
                .insert_source(
                    Generic::new(ipc_fd, Interest::READ, Mode::Level),
                    |_readiness, _fd, state| {
                        state.on_ipc_ready();
                        Ok(PostAction::Continue)
                    },
                )
                .map_err(|e| format!("Failed registering IPC listener in calloop: {e}"))?;
            self.ipc_token = Some(token);
        }

        let watch_fd = self.watcher.try_clone_fd()?;
        let watch_token = self
            .loop_handle
            .insert_source(
                Generic::new(watch_fd, Interest::READ, Mode::Level),
                |_readiness, _fd, state| {
                    state.on_inotify_ready();
                    Ok(PostAction::Continue)
                },
            )
            .map_err(|e| format!("Failed registering inotify fd in calloop: {e}"))?;
        self.watcher_token = Some(watch_token);

        let sig_fd = self.signal_fd.try_clone_fd()?;
        let sig_token = self
            .loop_handle
            .insert_source(
                Generic::new(sig_fd, Interest::READ, Mode::Level),
                |_readiness, _fd, state| {
                    state.on_signal_ready();
                    Ok(PostAction::Continue)
                },
            )
            .map_err(|e| format!("Failed registering signalfd in calloop: {e}"))?;
        self.signal_token = Some(sig_token);

        let frame_fd = self.frame_timer.try_clone_fd()?;
        let frame_token = self
            .loop_handle
            .insert_source(
                Generic::new(frame_fd, Interest::READ, Mode::Level),
                |_readiness, _fd, state| {
                    state.on_frame_timer();
                    Ok(PostAction::Continue)
                },
            )
            .map_err(|e| format!("Failed registering frame timerfd in calloop: {e}"))?;
        self.frame_timer_token = Some(frame_token);

        let backoff_fd = self.cava_backoff_timer.try_clone_fd()?;
        let backoff_token = self
            .loop_handle
            .insert_source(
                Generic::new(backoff_fd, Interest::READ, Mode::Level),
                |_readiness, _fd, state| {
                    state.on_cava_backoff_timer();
                    Ok(PostAction::Continue)
                },
            )
            .map_err(|e| format!("Failed registering Cava backoff timerfd in calloop: {e}"))?;
        self.cava_backoff_token = Some(backoff_token);

        let debounce_fd = self.debounce_timer.try_clone_fd()?;
        let debounce_token = self
            .loop_handle
            .insert_source(
                Generic::new(debounce_fd, Interest::READ, Mode::Level),
                |_readiness, _fd, state| {
                    state.on_debounce_timer();
                    Ok(PostAction::Continue)
                },
            )
            .map_err(|e| format!("Failed registering reload debounce timerfd in calloop: {e}"))?;
        self.debounce_timer_token = Some(debounce_token);

        let retry_fd = self.watch_retry_timer.try_clone_fd()?;
        let retry_token = self
            .loop_handle
            .insert_source(
                Generic::new(retry_fd, Interest::READ, Mode::Level),
                |_readiness, _fd, state| {
                    state.on_watch_retry_timer();
                    Ok(PostAction::Continue)
                },
            )
            .map_err(|e| format!("Failed registering watch retry timerfd in calloop: {e}"))?;
        self.watch_retry_token = Some(retry_token);

        Ok(())
    }

    fn init_watches(&mut self) {
        let ensured = self.watcher.ensure_watches();
        if ensured.needs_retry {
            self.watch_retry_timer.arm_oneshot(MISSING_DIR_RETRY);
        } else {
            self.watch_retry_timer.disarm();
        }
    }

    fn on_watch_retry_timer(&mut self) {
        let _ = self.watch_retry_timer.drain();
        let ensured = self.watcher.ensure_watches();
        if ensured.needs_retry {
            self.watch_retry_timer.arm_oneshot(MISSING_DIR_RETRY);
        } else {
            self.watch_retry_timer.disarm();
        }
        if ensured.config_dir_appeared || ensured.colors_dir_appeared {
            self.schedule_reload(ensured.config_dir_appeared, ensured.colors_dir_appeared);
        }
    }

    fn on_inotify_ready(&mut self) {
        let events = self.watcher.poll_events();
        if events.watches_invalidated {
            self.init_watches();
        }
        if events.any_reload() {
            self.schedule_reload(events.config_changed, events.colors_changed);
        }
    }

    fn schedule_reload(&mut self, config_changed: bool, colors_changed: bool) {
        let now = Instant::now();
        if let Some(delay) = self.debouncer.record(config_changed, colors_changed, now) {
            self.debounce_timer.arm_oneshot(delay);
        }
    }

    fn on_debounce_timer(&mut self) {
        let _ = self.debounce_timer.drain();
        let now = Instant::now();
        if let Some(pending) = self.debouncer.take_if_due(now) {
            self.execute_reload(pending.config, pending.colors);
        } else if let Some(rem) = self.debouncer.remaining(now) {
            self.debounce_timer.arm_oneshot(rem);
        }
    }

    fn execute_reload(&mut self, reload_config: bool, reload_colors: bool) {
        let old_config = self.config.clone();
        let mut config_changed = false;
        let mut colors_changed = false;

        if reload_config {
            match load_json_object(&self.config_path) {
                Ok(map) => {
                    let parsed = Config::from_map(&map);
                    if parsed != self.config {
                        self.config = parsed;
                        config_changed = true;
                    }
                }
                Err(LoadJsonError::NotFound) => {
                    // Preserve active in-memory settings across transient file absence.
                }
                Err(LoadJsonError::Invalid(reason)) => {
                    eprintln!("Retaining active configuration: {reason}");
                }
            }
        }

        if reload_colors && self.theme.reload_if_changed() {
            colors_changed = true;
        }

        if config_changed {
            self.apply_config_transition(&old_config);
        } else if colors_changed {
            self.dsp.mark_dirty();
            self.dsp_force_step = true;
            self.wayland.on_visual_change();
            self.maybe_render_or_arm();
        }
    }

    fn apply_config_transition(&mut self, old: &Config) {
        let new = self.config.clone();

        // Explicit GPU toggle always grants a fresh hardware attempt, even while disabled.
        if old.gpu_acceleration != new.gpu_acceleration {
            self.wayland.reset_gpu_failure();
        }

        self.dsp.ensure_bars(new.bars as usize);
        self.cava.ensure_bars(new.bars as usize);

        if old.enabled != new.enabled {
            if new.enabled {
                self.dsp.mark_dirty();
                self.dsp_force_step = true;
                self.last_dsp_time = None;
                self.wayland.reconcile(&new, self.overlay);
                self.start_cava();
                self.maybe_render_or_arm();
            } else {
                self.stop_cava();
                self.disarm_frame_timer();
                self.last_dsp_time = None;
                self.wayland.reconcile(&new, self.overlay);
            }
            return;
        }

        if !new.enabled {
            return;
        }

        if old.cava_settings_differ(&new) {
            self.start_cava();
        }

        if old.surface_layout_differs(&new)
            || old.glass_blur != new.glass_blur
            || old.gpu_acceleration != new.gpu_acceleration
        {
            self.wayland.reconcile(&new, self.overlay);
        }

        self.dsp.mark_dirty();
        self.dsp_force_step = true;
        self.wayland.on_visual_change();
        self.maybe_render_or_arm();
    }

    fn on_wayland_events(&mut self, events: WaylandEvents) {
        if events.outputs_changed || events.surface_closed {
            self.wayland.reconcile(&self.config, self.overlay);
            self.dsp.mark_dirty();
            self.dsp_force_step = true;
            self.wayland.on_visual_change();
        }
        if events.surfaces_configured {
            self.dsp.mark_dirty();
            self.dsp_force_step = true;
            self.wayland.on_visual_change();
        }
        if events.outputs_changed
            || events.surfaces_configured
            || events.frame_done
            || events.surface_closed
        {
            self.maybe_render_or_arm();
        }
    }

    fn on_signal_ready(&mut self) {
        let batch = self.signal_fd.drain();
        if batch.quit {
            self.shutting_down = true;
            self.loop_signal.stop();
            return;
        }
        if batch.child_exited {
            self.on_cava_sigchld();
            if reap_exited_children(self.cava.pid()) {
                self.cava.clear_reaped_child();
                if let Some(token) = self.cava_pipe_token.take() {
                    self.loop_handle.remove(token);
                }
                self.finish_cava_disconnect();
            }
        }
        if batch.reload {
            self.debouncer.clear();
            self.debounce_timer.disarm();
            self.wayland.invalidate_blur_cache();
            self.execute_reload(true, true);
            self.wayland.sync_blur_rule(self.config.glass_blur);
        }
    }

    fn on_ipc_ready(&mut self) {
        // Temporarily take ownership so `accept_pending` can call `&mut self` handlers cleanly.
        let Some(server) = self.ipc_server.take() else {
            return;
        };
        server.accept_pending(|cmd| self.handle_ipc_command(cmd));
        self.ipc_server = Some(server);
    }

    /// Executes IPC commands synchronously before the socket writes its `ok`/`err` reply.
    fn handle_ipc_command(&mut self, cmd: IpcCommand) -> IpcResponse {
        match cmd {
            IpcCommand::Toggle => self.apply_enabled_command(None),
            IpcCommand::Enable => self.apply_enabled_command(Some(true)),
            IpcCommand::Disable => self.apply_enabled_command(Some(false)),
            IpcCommand::Overlay => {
                self.overlay = !self.overlay;
                self.dsp.mark_dirty();
                self.dsp_force_step = true;
                self.wayland.on_visual_change();
                if self.config.enabled {
                    self.wayland.reconcile(&self.config, self.overlay);
                    self.maybe_render_or_arm();
                }
                IpcResponse::ok()
            }
            IpcCommand::Reload => {
                self.debouncer.clear();
                self.debounce_timer.disarm();
                self.wayland.invalidate_blur_cache();
                self.execute_reload(true, true);
                self.wayland.sync_blur_rule(self.config.glass_blur);
                IpcResponse::ok()
            }
            IpcCommand::Status => {
                let snapshot = build_status_snapshot(
                    &self.config,
                    self.overlay,
                    self.wayland.renderer_kind(&self.config).as_str(),
                    self.wayland.gpu_adapter_name().map(ToString::to_string),
                    self.wayland.active_output_names(),
                    self.cava.is_running(),
                );
                match serde_json::to_string(&snapshot) {
                    Ok(json) => IpcResponse::ok_payload(json),
                    Err(err) => IpcResponse::err(format!("status serialization failed: {err}")),
                }
            }
        }
    }

    fn apply_enabled_command(&mut self, target: Option<bool>) -> IpcResponse {
        let old_config = self.config.clone();
        let transition = resolve_enabled_command(&self.config_path, &old_config, target);
        if let Some(ref warn) = transition.save_warning {
            eprintln!("Warning: {warn}");
        }
        self.config = transition.new_config;
        if transition.runtime_changed {
            self.apply_config_transition(&old_config);
        }
        IpcResponse::ok()
    }

    // -------------------------------------------------------------------------
    // Cava subprocess lifecycle
    // -------------------------------------------------------------------------

    fn start_cava(&mut self) {
        self.stop_cava();
        if !self.config.enabled {
            return;
        }

        match self.cava.start(&self.config) {
            Ok(pipe_fd) => {
                let reg = self.loop_handle.insert_source(
                    Generic::new(pipe_fd, Interest::READ, Mode::Level),
                    |readiness, fd, state| {
                        if readiness.error {
                            state.on_cava_pipe_disconnected();
                            return Ok(PostAction::Remove);
                        }
                        match state.cava.read_fd(fd.as_raw_fd(), state.config.gain) {
                            AudioReadEvent::Data(outcome) => {
                                if outcome.active {
                                    state.dsp.mark_dirty();
                                    state.wayland.on_audio_activity();
                                    state.maybe_render_or_arm();
                                }
                                Ok(PostAction::Continue)
                            }
                            AudioReadEvent::WouldBlock => Ok(PostAction::Continue),
                            AudioReadEvent::Disconnected => {
                                state.on_cava_pipe_disconnected();
                                Ok(PostAction::Remove)
                            }
                        }
                    },
                );
                match reg {
                    Ok(token) => {
                        self.cava_pipe_token = Some(token);
                    }
                    Err(err) => {
                        eprintln!("Failed registering Cava pipe in calloop: {err}");
                        let delay = self.cava.handle_disconnect();
                        self.cava_backoff_timer.arm_oneshot(delay);
                    }
                }
            }
            Err(AudioStartError::MissingBinary) => {
                eprintln!("{}", AudioStartError::MissingBinary);
                // Keep daemon alive for idle wave without tight restart loops.
            }
            Err(err) => {
                eprintln!("{err}");
                let delay = crate::audio::next_backoff(self.cava.fail_count());
                self.cava_backoff_timer.arm_oneshot(delay);
            }
        }
    }

    fn stop_cava(&mut self) {
        self.cava_backoff_timer.disarm();
        if let Some(token) = self.cava_pipe_token.take() {
            self.loop_handle.remove(token);
        }
        self.cava.stop();
        self.dsp.mark_dirty();
        self.wayland.on_visual_change();
    }

    fn on_cava_pipe_disconnected(&mut self) {
        // Guard against double backoff if SIGCHLD already handled this exit.
        if self.cava_pipe_token.take().is_none() {
            return;
        }
        self.finish_cava_disconnect();
    }

    fn on_cava_sigchld(&mut self) {
        if !self.cava.try_reap_exited() {
            return;
        }
        if let Some(token) = self.cava_pipe_token.take() {
            self.loop_handle.remove(token);
        }
        self.finish_cava_disconnect();
    }

    fn finish_cava_disconnect(&mut self) {
        let delay = self.cava.handle_disconnect();
        self.dsp.mark_dirty();
        self.wayland.on_visual_change();
        self.maybe_render_or_arm();
        if self.config.enabled && !self.shutting_down {
            self.cava_backoff_timer.arm_oneshot(delay);
        }
    }

    fn on_cava_backoff_timer(&mut self) {
        let _ = self.cava_backoff_timer.drain();
        if self.config.enabled && !self.shutting_down {
            self.start_cava();
        }
    }

    // -------------------------------------------------------------------------
    // Per-surface VSync-tolerant frame pacing (wl_surface.frame() + timerfd)
    // -------------------------------------------------------------------------

    fn on_frame_timer(&mut self) {
        let _ = self.frame_timer.drain();
        self.frame_timer_armed = false;
        self.maybe_render_or_arm();
    }

    fn disarm_frame_timer(&mut self) {
        if self.frame_timer_armed {
            self.frame_timer.disarm();
            self.frame_timer_armed = false;
        }
    }

    /// Renders immediately onto every ready surface whose frame interval (within VSync
    /// phase tolerance) has elapsed; steps DSP at most once per tick; arms `timerfd`
    /// strictly for ready-but-not-yet-due surfaces and disarms completely when idle or
    /// waiting on compositor `frame_done` / `wl_buffer::Release` callbacks.
    fn maybe_render_or_arm(&mut self) {
        if !self.config.enabled || !self.wayland.has_active_surfaces() {
            self.disarm_frame_timer();
            self.last_dsp_time = None;
            return;
        }

        let needs_dsp = self.dsp.should_tick(self.cava.target_data(), &self.config);
        if !needs_dsp && self.wayland.all_idle_cleared() {
            self.disarm_frame_timer();
            self.last_dsp_time = None;
            return;
        }

        let now = Instant::now();
        let interval = frame_interval_for_fps(self.config.fps);
        let phase_tolerance = (interval / 4).min(MAX_VSYNC_PHASE_TOLERANCE);

        let probe = self
            .wayland
            .probe_pacing(now, interval, phase_tolerance, needs_dsp);
        if probe.due_count == 0 {
            if let Some(delay) = probe.next_ready_delay {
                self.arm_frame_timer(delay);
            } else {
                // Every surface is waiting on frame_done or wl_buffer::Release: sleep at 0% CPU.
                self.disarm_frame_timer();
            }
            return;
        }

        let should_step_dsp = self.dsp_force_step
            || self.last_dsp_time.is_none_or(|prev| {
                now.saturating_duration_since(prev) >= interval / 2
            })
            || (needs_dsp && self.dsp.current_frame().is_none());

        if should_step_dsp {
            let dt = match self.last_dsp_time {
                Some(prev) => now.saturating_duration_since(prev).as_secs_f32(),
                // Waking from idle settlement: advance by a single nominal frame step.
                None => interval.as_secs_f32(),
            };
            self.last_dsp_time = Some(now);
            self.dsp_force_step = false;
            let _ = self.dsp.step(self.cava.target_data(), &self.config, dt);
        }

        let frame = self.dsp.current_frame();
        let report = self.wayland.render_due(
            &self.config,
            self.theme.colors(),
            frame.as_ref(),
            now,
            interval,
            phase_tolerance,
        );

        let still_ticking = self.dsp.should_tick(self.cava.target_data(), &self.config);
        if report.all_idle_cleared && !still_ticking {
            self.disarm_frame_timer();
            self.last_dsp_time = None;
            return;
        }

        let post_probe =
            self.wayland
                .probe_pacing(now, interval, phase_tolerance, still_ticking);
        if let Some(delay) = post_probe.next_ready_delay {
            self.arm_frame_timer(delay);
        } else if post_probe.due_count > 0 {
            self.arm_frame_timer(interval);
        } else {
            // All surfaces are now awaiting compositor frame_done / wl_buffer::Release.
            self.disarm_frame_timer();
        }
    }

    fn arm_frame_timer(&mut self, delay: Duration) {
        self.frame_timer.arm_oneshot(delay);
        self.frame_timer_armed = true;
    }

    /// Cleanly unwinds every subsystem in strict reverse ownership order.
    fn shutdown(&mut self) {
        self.shutting_down = true;

        // 1. Stop & reap Cava subprocess and detach its stdout pipe.
        self.stop_cava();
        self.disarm_frame_timer();
        self.debounce_timer.disarm();
        self.watch_retry_timer.disarm();

        // 2. Unregister every calloop event source (closes cloned fds).
        for token in [
            self.wayland_token.take(),
            self.ipc_token.take(),
            self.watcher_token.take(),
            self.signal_token.take(),
            self.frame_timer_token.take(),
            self.cava_backoff_token.take(),
            self.debounce_timer_token.take(),
            self.watch_retry_token.take(),
            self.cava_pipe_token.take(),
        ]
        .into_iter()
        .flatten()
        {
            self.loop_handle.remove(token);
        }

        // 3. Destroy Wayland surfaces and GPU contexts strictly before display disconnect.
        self.wayland.shutdown();

        // 4. Unlink and close the owned Unix IPC socket before releasing InstanceLock.
        self.ipc_server = None;
    }
}

/// Top-level Dusky Waves daemon owning the `calloop` event loop and single-instance lock.
///
/// Field drop order ensures `state` and `event_loop` unwind strictly before `_instance_lock`.
pub struct Daemon {
    event_loop: EventLoop<'static, DaemonState>,
    state: DaemonState,
    _instance_lock: InstanceLock,
}

impl Daemon {
    /// Initializes all daemon subsystems in safe lock -> Wayland -> GPU -> IPC order.
    pub fn new(options: DaemonOptions) -> Result<Self, String> {
        // Ignore SIGPIPE so closed client sockets or Cava pipes return EPIPE cleanly.
        unsafe {
            libc::signal(libc::SIGPIPE, libc::SIG_IGN);
        }

        // 1. Acquire exclusive single-instance lock before touching the control socket.
        let instance_lock = match InstanceLock::acquire_default()? {
            Some(lock) => lock,
            None => {
                return Err("Another dusky_waves instance is already running.".to_string());
            }
        };

        // 2. Connect to Wayland compositor (single-threaded Unix socket) and read outputs
        //    plus optional one-shot zwp_linux_dmabuf_v1 main_device feedback.
        let (wayland, wayland_reg) =
            WaylandManager::connect(options.namespace, options.apply_hyprland_rules)?;

        // 3. Pin primary GPU drivers strictly on the main thread before graphics or child init.
        gpu::optimize_environment(wayland.main_device_dev_t());

        // 4. Bind control Unix socket (safe to replace any stale socket now that lock is held).
        let ipc_server = IpcServer::bind_default()?;

        // 5. Load or bootstrap configuration and Matugen colors.
        let cfg_path = config_file();
        let config = load_or_bootstrap_config(&cfg_path);
        let theme = ThemeLoader::new();

        // 6. Initialize Linux inotify, signalfd, and monotonic timerfds.
        let watcher = DirWatcher::new_default()?;
        let signal_fd = SignalFd::install()?;
        let frame_timer = TimerFd::new()?;
        let cava_backoff_timer = TimerFd::new()?;
        let debounce_timer = TimerFd::new()?;
        let watch_retry_timer = TimerFd::new()?;

        // 7. Create single-threaded calloop event loop.
        let event_loop = EventLoop::<DaemonState>::try_new()
            .map_err(|e| format!("Failed creating calloop event loop: {e}"))?;
        let loop_handle = event_loop.handle();
        let loop_signal = event_loop.get_signal();

        let dsp = DspState::new(config.bars as usize);
        let cava = CavaManager::new(config.bars as usize);

        let mut state = DaemonState {
            config_path: cfg_path,
            config,
            theme,
            dsp,
            cava,
            wayland,
            ipc_server: Some(ipc_server),
            watcher,
            debouncer: ReloadDebouncer::new(),
            signal_fd,
            frame_timer,
            cava_backoff_timer,
            debounce_timer,
            watch_retry_timer,
            loop_handle,
            loop_signal,
            wayland_token: None,
            ipc_token: None,
            watcher_token: None,
            signal_token: None,
            frame_timer_token: None,
            cava_backoff_token: None,
            debounce_timer_token: None,
            watch_retry_token: None,
            cava_pipe_token: None,
            overlay: false,
            last_dsp_time: None,
            dsp_force_step: true,
            frame_timer_armed: false,
            shutting_down: false,
        };

        state.register_static_sources(wayland_reg)?;
        state.init_watches();
        state.wayland.reconcile(&state.config, state.overlay);
        if state.config.enabled {
            state.start_cava();
            state.maybe_render_or_arm();
        }

        Ok(Self {
            event_loop,
            state,
            _instance_lock: instance_lock,
        })
    }

    /// Runs the single-threaded event loop until `SIGINT`/`SIGTERM`, then performs
    /// deterministic teardown before returning `Ok(())`.
    pub fn run(mut self) -> Result<(), String> {
        let run_result = self
            .event_loop
            .run(None, &mut self.state, |state| {
                state.wayland.flush();
            })
            .map_err(|e| format!("Daemon event loop error: {e}"));

        self.state.shutdown();
        run_result
    }
}

/// Convenience entrypoint used by `main.rs` to launch and run the daemon.
pub fn run(options: DaemonOptions) -> Result<(), String> {
    let daemon = Daemon::new(options)?;
    daemon.run()
}

/// Computes the monotonic frame interval for a target FPS (`1..=240`).
pub fn frame_interval_for_fps(fps: u32) -> Duration {
    let clamped = fps.clamp(1, 240) as u64;
    Duration::from_nanos(1_000_000_000 / clamped)
}

/// Builds the serializable [`StatusSnapshot`] returned for `dusky_waves status`.
pub fn build_status_snapshot(
    config: &Config,
    overlay: bool,
    renderer: &str,
    gpu_adapter: Option<String>,
    outputs: Vec<String>,
    cava_running: bool,
) -> StatusSnapshot {
    StatusSnapshot {
        enabled: config.enabled,
        overlay,
        style: config.style.as_str().to_string(),
        position: config.position.as_str().to_string(),
        bars: config.bars,
        fps: config.fps,
        renderer: renderer.to_string(),
        gpu_adapter,
        outputs,
        cava_running,
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::thread;

    #[test]
    fn timerfd_arms_fires_drains_and_disarms() {
        let timer = TimerFd::new().unwrap();
        assert_eq!(timer.drain(), 0);

        timer.arm_oneshot(Duration::from_millis(10));
        let deadline = Instant::now() + Duration::from_millis(500);
        let mut fired = 0u64;
        while Instant::now() < deadline {
            fired = timer.drain();
            if fired > 0 {
                break;
            }
            thread::sleep(Duration::from_millis(5));
        }
        assert!(fired >= 1, "timerfd did not fire within 500 ms");

        // Oneshot must not re-fire after drain.
        thread::sleep(Duration::from_millis(20));
        assert_eq!(timer.drain(), 0);

        // Armed timer that is disarmed before expiry must not fire.
        timer.arm_oneshot(Duration::from_millis(15));
        timer.disarm();
        thread::sleep(Duration::from_millis(30));
        assert_eq!(timer.drain(), 0);
    }

    #[test]
    fn frame_interval_clamps_fps_safely() {
        assert_eq!(frame_interval_for_fps(0), Duration::from_secs(1));
        assert_eq!(frame_interval_for_fps(1), Duration::from_secs(1));
        assert_eq!(
            frame_interval_for_fps(60),
            Duration::from_nanos(1_000_000_000 / 60)
        );
        assert_eq!(
            frame_interval_for_fps(240),
            Duration::from_nanos(1_000_000_000 / 240)
        );
        assert_eq!(frame_interval_for_fps(999), frame_interval_for_fps(240));
    }

    #[test]
    fn status_snapshot_serializes_all_required_fields() {
        let cfg = Config::default();
        let snap = build_status_snapshot(
            &cfg,
            true,
            "wgpu-vulkan",
            Some("Intel(R) Iris(R) Xe Graphics".into()),
            vec!["DP-1".into(), "HDMI-A-1".into()],
            true,
        );
        let raw = serde_json::to_string(&snap).unwrap();
        let parsed: StatusSnapshot = serde_json::from_str(&raw).unwrap();
        assert_eq!(parsed, snap);
        assert!(parsed.overlay);
        assert_eq!(parsed.renderer, "wgpu-vulkan");
        assert_eq!(
            parsed.gpu_adapter.as_deref(),
            Some("Intel(R) Iris(R) Xe Graphics")
        );
        assert_eq!(parsed.outputs.len(), 2);
    }
}
