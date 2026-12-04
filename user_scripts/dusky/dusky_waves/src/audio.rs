//! Managed Cava 1.0.0 PipeWire audio subprocess using 16-bit unsigned little-endian
//! binary raw frames (`0..=65530`, stereo layout) with backlog draining and backoff.

use crate::config::{Config, MAX_BARS, atomic_write_text, cava_config_file};
use crate::dsp::AUDIO_ACTIVE_THRESHOLD;
use crate::gpu;
use std::env;
use std::io::ErrorKind;
use std::os::fd::{AsRawFd, OwnedFd, RawFd};
use std::os::unix::process::CommandExt;
use std::path::{Path, PathBuf};
use std::process::{Child, Command, Stdio};
use std::thread;
use std::time::{Duration, Instant};

/// Documented Cava 1.0.0 maximum 16-bit binary sample amplitude (`0..65530`).
pub const CAVA_MAX_SAMPLE: f32 = 65_530.0;

/// Upper bound on buffered raw stdout bytes before dropping corrupted/unaligned backlog.
pub const MAX_AUDIO_BUFFER_BYTES: usize = 1_048_576;

const READ_CHUNK_BYTES: usize = 65_536;
const STOP_GRACE_PERIOD: Duration = Duration::from_millis(200);

/// Result of feeding raw bytes into [`FrameDecoder`].
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct DecodeOutcome {
    /// `true` if at least one complete frame was decoded into the output slice.
    pub decoded_frame: bool,
    /// `true` if any band in the newest decoded frame exceeded [`AUDIO_ACTIVE_THRESHOLD`].
    pub active: bool,
}

/// Result of a non-blocking read from Cava's stdout pipe.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum AudioReadEvent {
    Data(DecodeOutcome),
    WouldBlock,
    Disconnected,
}

/// Failure modes when starting the Cava subprocess.
#[derive(Debug, Clone, PartialEq, Eq)]
pub enum AudioStartError {
    MissingBinary,
    ConfigWrite(String),
    Spawn(String),
}

impl std::fmt::Display for AudioStartError {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        match self {
            Self::MissingBinary => {
                write!(
                    f,
                    "cava binary not found in PATH; install the 'cava' package"
                )
            }
            Self::ConfigWrite(err) => write!(f, "failed writing Cava config: {err}"),
            Self::Spawn(err) => write!(f, "failed spawning Cava subprocess: {err}"),
        }
    }
}

/// Stateful streaming decoder for Cava's packed 16-bit little-endian binary frames.
///
/// Accumulates partial reads across frame and sample boundaries and drains multi-frame
/// backlogs in a single pass so rendering always observes the newest complete frame.
#[derive(Debug, Clone)]
pub struct FrameDecoder {
    bars: usize,
    buffer: Vec<u8>,
}

impl FrameDecoder {
    /// Creates a new decoder sized for `bars` frequency bands.
    pub fn new(bars: usize) -> Self {
        let n = bars.clamp(1, MAX_BARS);
        Self {
            bars: n,
            buffer: Vec::with_capacity(n * 2 * 4),
        }
    }

    /// Updates the expected band count, clearing stale partial frame bytes if changed.
    pub fn set_bars(&mut self, bars: usize) {
        let n = bars.clamp(1, MAX_BARS);
        if self.bars != n {
            self.bars = n;
            self.buffer.clear();
        }
    }

    /// Exact byte length of one complete 16-bit frame (`bars * 2`).
    pub const fn frame_bytes(&self) -> usize {
        self.bars * 2
    }

    /// Clears any buffered trailing partial frame bytes.
    pub fn clear(&mut self) {
        self.buffer.clear();
    }

    /// Returns the number of currently buffered incomplete bytes.
    pub fn pending_bytes(&self) -> usize {
        self.buffer.len()
    }

    /// Appends raw bytes, decodes only the newest complete frame into `out`,
    /// and retains any trailing `< frame_bytes` partial bytes for the next read.
    pub fn push_bytes(&mut self, bytes: &[u8], gain: f32, out: &mut [f32]) -> DecodeOutcome {
        let frame_bytes = self.frame_bytes();
        if frame_bytes == 0 || out.len() < self.bars {
            return DecodeOutcome {
                decoded_frame: false,
                active: false,
            };
        }

        if self.buffer.len().saturating_add(bytes.len()) > MAX_AUDIO_BUFFER_BYTES {
            self.buffer.clear();
            return DecodeOutcome {
                decoded_frame: false,
                active: false,
            };
        }

        self.buffer.extend_from_slice(bytes);
        if self.buffer.len() < frame_bytes {
            return DecodeOutcome {
                decoded_frame: false,
                active: false,
            };
        }

        let complete_frames = self.buffer.len() / frame_bytes;
        let last_frame_start = (complete_frames - 1) * frame_bytes;
        let frame = &self.buffer[last_frame_start..last_frame_start + frame_bytes];
        let safe_gain = if gain.is_finite() { gain.max(0.0) } else { 1.0 };

        let mut active = false;
        for (i, &pair) in frame.as_chunks::<2>().0.iter().enumerate() {
            let sample = u16::from_le_bytes(pair);
            let mut value = ((sample as f32 / CAVA_MAX_SAMPLE) * safe_gain).clamp(0.0, 1.0);
            if value <= AUDIO_ACTIVE_THRESHOLD {
                value = 0.0;
            } else {
                active = true;
            }
            out[i] = value;
        }

        let consumed = complete_frames * frame_bytes;
        self.buffer.drain(..consumed);

        DecodeOutcome {
            decoded_frame: true,
            active,
        }
    }
}

/// Manages the lifecycle, configuration generation, pipe decoding, and restart
/// backoff of the Cava 1.0.0 PipeWire subprocess.
pub struct CavaManager {
    config_path: PathBuf,
    child: Option<Child>,
    decoder: FrameDecoder,
    target_data: Vec<f32>,
    read_buf: Vec<u8>,
    fail_count: u32,
    missing_notified: bool,
}

impl CavaManager {
    /// Creates a manager writing its generated config to `$XDG_CACHE_HOME/dusky/cava_waves.conf`.
    pub fn new(bars: usize) -> Self {
        Self::with_config_path(bars, cava_config_file())
    }

    /// Creates a manager with an explicit Cava configuration path (useful for isolated tests).
    pub fn with_config_path(bars: usize, config_path: PathBuf) -> Self {
        let n = bars.clamp(1, MAX_BARS);
        Self {
            config_path,
            child: None,
            decoder: FrameDecoder::new(n),
            target_data: vec![0.0; n],
            read_buf: vec![0u8; READ_CHUNK_BYTES],
            fail_count: 0,
            missing_notified: false,
        }
    }

    /// Returns the most recently decoded normalized frequency amplitudes (`0.0..=1.0`).
    pub fn target_data(&self) -> &[f32] {
        &self.target_data
    }

    /// Returns `true` when a Cava child process handle is currently tracked.
    pub const fn is_running(&self) -> bool {
        self.child.is_some()
    }

    /// Returns the PID of the currently tracked Cava subprocess, if running.
    pub fn pid(&self) -> Option<libc::pid_t> {
        self.child.as_ref().map(|c| c.id() as libc::pid_t)
    }

    /// Clears internal child tracking when Cava was already reaped externally by `waitpid`.
    pub fn clear_reaped_child(&mut self) {
        self.child = None;
        self.decoder.clear();
        self.target_data.fill(0.0);
    }

    /// Current consecutive failure count used for exponential restart backoff.
    pub const fn fail_count(&self) -> u32 {
        self.fail_count
    }

    /// Resizes target and decoder buffers when `config.bars` changes.
    pub fn ensure_bars(&mut self, bars: usize) {
        let n = bars.clamp(1, MAX_BARS);
        self.decoder.set_bars(n);
        if self.target_data.len() != n {
            self.target_data.clear();
            self.target_data.resize(n, 0.0);
        }
    }

    /// Starts (or restarts) Cava with the current normalized [`Config`], returning
    /// the non-blocking `OwnedFd` of Cava's stdout pipe for event-loop registration.
    pub fn start(&mut self, config: &Config) -> Result<OwnedFd, AudioStartError> {
        self.stop();
        self.ensure_bars(config.bars as usize);

        let Some(cava_bin) = find_in_path("cava") else {
            if !self.missing_notified {
                self.missing_notified = true;
                notify_user(
                    "Dusky Waves Warning",
                    "cava package is missing. Install with: sudo pacman -S cava",
                    "normal",
                );
            }
            return Err(AudioStartError::MissingBinary);
        };
        self.missing_notified = false;

        let conf_text = generate_cava_config_text(config);
        atomic_write_text(&self.config_path, &conf_text).map_err(|err| {
            self.fail_count = self.fail_count.saturating_add(1);
            AudioStartError::ConfigWrite(err)
        })?;

        let parent_pid = unsafe { libc::getpid() };
        let mut cmd = Command::new(&cava_bin);
        gpu::inherit_session_environment(&mut cmd);
        cmd.arg("-p")
            .arg(&self.config_path)
            .stdin(Stdio::null())
            .stdout(Stdio::piped())
            .stderr(Stdio::inherit());

        // Ensure Cava exits automatically if the daemon dies abruptly (e.g. SIGKILL).
        // SAFETY: Only async-signal-safe libc syscalls (`prctl`, `getppid`, `raise`) run in child.
        unsafe {
            cmd.pre_exec(move || {
                let _ = libc::prctl(libc::PR_SET_PDEATHSIG, libc::SIGTERM);
                if libc::getppid() != parent_pid {
                    let _ = libc::raise(libc::SIGTERM);
                }
                Ok(())
            });
        }

        let mut child = cmd.spawn().map_err(|err| {
            self.fail_count = self.fail_count.saturating_add(1);
            AudioStartError::Spawn(err.to_string())
        })?;

        let Some(stdout) = child.stdout.take() else {
            let _ = child.kill();
            let _ = child.wait();
            self.fail_count = self.fail_count.saturating_add(1);
            return Err(AudioStartError::Spawn(
                "Cava stdout pipe was not attached".to_string(),
            ));
        };

        let owned_fd: OwnedFd = stdout.into();
        if let Err(err) = set_nonblocking_cloexec(owned_fd.as_raw_fd()) {
            let _ = child.kill();
            let _ = child.wait();
            self.fail_count = self.fail_count.saturating_add(1);
            return Err(AudioStartError::Spawn(err));
        }

        self.decoder.clear();
        self.child = Some(child);
        Ok(owned_fd)
    }

    /// Drains all currently available bytes from Cava's non-blocking stdout `fd` until
    /// `WouldBlock` (capped at [`MAX_AUDIO_BUFFER_BYTES`] per cycle) using the reusable
    /// heap buffer, decoding the newest complete frame into `target_data`.
    pub fn read_fd(&mut self, fd: RawFd, gain: f32) -> AudioReadEvent {
        let mut any_decoded = false;
        let mut latest_active = false;
        let mut total_read = 0usize;

        loop {
            let remaining_cap = MAX_AUDIO_BUFFER_BYTES.saturating_sub(total_read);
            if remaining_cap == 0 {
                break;
            }
            let to_read = self.read_buf.len().min(remaining_cap);
            let n = unsafe { libc::read(fd, self.read_buf.as_mut_ptr().cast(), to_read) };
            if n > 0 {
                let count = n as usize;
                total_read += count;
                let outcome =
                    self.decoder
                        .push_bytes(&self.read_buf[..count], gain, &mut self.target_data);
                if outcome.decoded_frame {
                    any_decoded = true;
                    latest_active = outcome.active;
                    self.fail_count = 0;
                }
            } else if n == 0 {
                return AudioReadEvent::Disconnected;
            } else {
                let err = std::io::Error::last_os_error();
                if err.kind() == ErrorKind::Interrupted {
                    continue;
                }
                if err.kind() == ErrorKind::WouldBlock {
                    break;
                }
                return AudioReadEvent::Disconnected;
            }
        }

        if total_read > 0 {
            AudioReadEvent::Data(DecodeOutcome {
                decoded_frame: any_decoded,
                active: latest_active,
            })
        } else {
            AudioReadEvent::WouldBlock
        }
    }

    /// Handles unexpected pipe EOF/error or child termination: reaps the child,
    /// clears stale audio targets, increments `fail_count`, and returns the backoff delay.
    pub fn handle_disconnect(&mut self) -> Duration {
        self.stop();
        self.fail_count = self.fail_count.saturating_add(1);
        next_backoff(self.fail_count)
    }

    /// Performs a non-blocking check (e.g. on `SIGCHLD`) and reaps Cava if it exited.
    /// Returns `true` if the tracked child has terminated.
    pub fn try_reap_exited(&mut self) -> bool {
        let Some(child) = self.child.as_mut() else {
            return false;
        };
        match child.try_wait() {
            Ok(Some(_status)) => {
                self.child = None;
                self.decoder.clear();
                self.target_data.fill(0.0);
                true
            }
            Ok(None) => false,
            Err(_) => {
                self.child = None;
                self.decoder.clear();
                self.target_data.fill(0.0);
                true
            }
        }
    }

    /// Gracefully terminates (`SIGTERM`), waits up to 200 ms, escalates to `SIGKILL` if needed,
    /// reaps the child, and clears buffered audio state.
    pub fn stop(&mut self) {
        if let Some(mut child) = self.child.take() {
            let pid = child.id() as libc::pid_t;
            if pid > 0 {
                unsafe {
                    let _ = libc::kill(pid, libc::SIGTERM);
                }
            }

            let deadline = Instant::now() + STOP_GRACE_PERIOD;
            let mut exited = false;
            while Instant::now() < deadline {
                match child.try_wait() {
                    Ok(Some(_)) => {
                        exited = true;
                        break;
                    }
                    Ok(None) => thread::sleep(Duration::from_millis(5)),
                    Err(_) => {
                        exited = true;
                        break;
                    }
                }
            }

            if !exited {
                let _ = child.kill();
                let _ = child.wait();
            }
        }

        self.decoder.clear();
        self.target_data.fill(0.0);
    }
}

impl Drop for CavaManager {
    fn drop(&mut self) {
        self.stop();
    }
}

/// Non-blockingly reaps any exited child processes (e.g. one-shot `notify-send` helpers)
/// via `waitpid(-1, WNOHANG)` so zombies never accumulate on `SIGCHLD`.
///
/// Returns `true` if the reaped batch included `cava_pid`.
pub fn reap_exited_children(cava_pid: Option<libc::pid_t>) -> bool {
    let mut reaped_cava = false;
    loop {
        let mut status: libc::c_int = 0;
        let pid = unsafe { libc::waitpid(-1, &mut status, libc::WNOHANG) };
        if pid > 0 {
            if cava_pid == Some(pid) {
                reaped_cava = true;
            }
            continue;
        }
        if pid < 0 && std::io::Error::last_os_error().kind() == ErrorKind::Interrupted {
            continue;
        }
        break;
    }
    reaped_cava
}

/// Computes bounded exponential restart backoff (`0.25 s * 2^min(7, fail_count)`, capped at `30 s`).
pub fn next_backoff(fail_count: u32) -> Duration {
    let shift = fail_count.min(7);
    let ms = 250u64.saturating_mul(1u64 << shift);
    Duration::from_millis(ms.min(30_000))
}

/// Generates the Cava 1.0.0 INI configuration for PipeWire 16-bit binary stereo output.
///
/// Leaves `[input] active` and `[general] sleep_timer` at Cava's default (`0`) so
/// PipeWire can suspend idle sinks without burning CPU.
pub fn generate_cava_config_text(config: &Config) -> String {
    let noise = (config.cava_noise_reduction.clamp(0.0, 1.0) * 100.0).round() as u32;
    let noise = noise.min(100);

    let sanitized_source = config.cava_source.trim();
    let source_line = if !sanitized_source.is_empty()
        && !sanitized_source
            .bytes()
            .any(|b| matches!(b, b'\r' | b'\n' | b'\0'))
    {
        format!("source = {sanitized_source}\n")
    } else {
        String::new()
    };

    format!(
        "[general]\n\
framerate = {}\n\
bars = {}\n\
lower_cutoff_freq = {}\n\
higher_cutoff_freq = {}\n\
\n\
[input]\n\
method = pipewire\n\
{}\
\n\
[output]\n\
method = raw\n\
raw_target = /dev/stdout\n\
data_format = binary\n\
bit_format = 16bit\n\
channels = stereo\n\
\n\
[smoothing]\n\
monstercat = 1\n\
noise_reduction = {}\n",
        config.fps, config.bars, config.cava_lower_freq, config.cava_upper_freq, source_line, noise,
    )
}

/// Searches `PATH` at runtime for an executable file named `binary`.
pub fn find_in_path(binary: &str) -> Option<PathBuf> {
    let path_var = env::var_os("PATH")?;
    for dir in env::split_paths(&path_var) {
        let candidate = dir.join(binary);
        if is_executable_file(&candidate) {
            return Some(candidate);
        }
    }
    None
}

fn is_executable_file(path: &Path) -> bool {
    let Ok(meta) = std::fs::metadata(path) else {
        return false;
    };
    if !meta.is_file() {
        return false;
    }
    use std::os::unix::fs::PermissionsExt;
    (meta.permissions().mode() & 0o111) != 0
}

fn set_nonblocking_cloexec(fd: RawFd) -> Result<(), String> {
    let flags = unsafe { libc::fcntl(fd, libc::F_GETFL) };
    if flags < 0 {
        return Err(format!(
            "fcntl(F_GETFL) failed: {}",
            std::io::Error::last_os_error()
        ));
    }
    if unsafe { libc::fcntl(fd, libc::F_SETFL, flags | libc::O_NONBLOCK) } < 0 {
        return Err(format!(
            "fcntl(F_SETFL) failed: {}",
            std::io::Error::last_os_error()
        ));
    }
    let fd_flags = unsafe { libc::fcntl(fd, libc::F_GETFD) };
    if fd_flags >= 0 {
        unsafe {
            let _ = libc::fcntl(fd, libc::F_SETFD, fd_flags | libc::FD_CLOEXEC);
        }
    }
    Ok(())
}

/// Sends a best-effort desktop notification via `notify-send` if installed.
pub fn notify_user(title: &str, body: &str, urgency: &str) {
    let Some(bin) = find_in_path("notify-send") else {
        return;
    };
    let mut cmd = Command::new(bin);
    gpu::inherit_session_environment(&mut cmd);
    let _ = cmd
        .args(["-u", urgency, "-a", "Dusky Waves", title, body])
        .stdin(Stdio::null())
        .stdout(Stdio::null())
        .stderr(Stdio::null())
        .spawn();
}

#[cfg(test)]
#[allow(clippy::field_reassign_with_default)]
mod tests {
    use super::*;
    use std::os::fd::FromRawFd;

    fn encode_frame(samples: &[u16]) -> Vec<u8> {
        let mut bytes = Vec::with_capacity(samples.len() * 2);
        for &s in samples {
            bytes.extend_from_slice(&s.to_le_bytes());
        }
        bytes
    }

    #[test]
    fn cava_config_generation_matches_1_0_0_binary_stereo_schema() {
        let mut cfg = Config::default();
        cfg.fps = 120;
        cfg.bars = 64;
        cfg.cava_lower_freq = 40;
        cfg.cava_upper_freq = 12_000;
        cfg.cava_noise_reduction = 0.77;
        cfg.cava_source = "auto".into();

        let text = generate_cava_config_text(&cfg);
        assert!(text.contains("framerate = 120\n"));
        assert!(text.contains("bars = 64\n"));
        assert!(text.contains("lower_cutoff_freq = 40\n"));
        assert!(text.contains("higher_cutoff_freq = 12000\n"));
        assert!(text.contains("[input]\nmethod = pipewire\nsource = auto\n"));
        assert!(!text.contains("active ="));
        assert!(!text.contains("sleep_timer"));
        assert!(text.contains("[output]\nmethod = raw\nraw_target = /dev/stdout\ndata_format = binary\nbit_format = 16bit\nchannels = stereo\n"));
        assert!(text.contains("[smoothing]\nmonstercat = 1\nnoise_reduction = 77\n"));

        // Reject newline INI injection even if set directly on struct.
        cfg.cava_source = "bad\n[output]\nmethod = x".into();
        let sanitized = generate_cava_config_text(&cfg);
        assert!(!sanitized.contains("source ="));
    }

    #[test]
    fn binary_decoder_scales_0_to_65530_saturates_gain_and_zeroes_low_signal() {
        let mut dec = FrameDecoder::new(4);
        let mut out = [0.0_f32; 4];

        // 65530 -> 1.0, 32765 -> 0.5, 65 -> ~0.00099 (zeroed <= 0.001), 65535 -> clamped 1.0
        let frame = encode_frame(&[65_530, 32_765, 65, 65_535]);
        let res = dec.push_bytes(&frame, 1.0, &mut out);
        assert!(res.decoded_frame);
        assert!(res.active);
        assert!((out[0] - 1.0).abs() < 1e-6);
        assert!((out[1] - 0.5).abs() < 1e-5);
        assert_eq!(out[2], 0.0);
        assert_eq!(out[3], 1.0);

        // Gain saturation clamps cleanly to 1.0.
        let half = encode_frame(&[32_765, 32_765, 0, 0]);
        let res2 = dec.push_bytes(&half, 5.0, &mut out);
        assert!(res2.decoded_frame && res2.active);
        assert_eq!(out, [1.0, 1.0, 0.0, 0.0]);

        // All low-signal frame clears active flag.
        let silent = encode_frame(&[10, 20, 30, 40]);
        let res3 = dec.push_bytes(&silent, 1.0, &mut out);
        assert!(res3.decoded_frame);
        assert!(!res3.active);
        assert_eq!(out, [0.0; 4]);
    }

    #[test]
    fn binary_decoder_handles_fragmented_frames_and_backlog_dropping() {
        let mut dec = FrameDecoder::new(4);
        let mut out = [0.0_f32; 4];

        let f1 = encode_frame(&[10_000, 20_000, 30_000, 40_000]);
        let f2 = encode_frame(&[65_530, 0, 65_530, 0]);
        let f3 = encode_frame(&[0, 32_765, 0, 32_765]);

        // Split f1 mid-sample (3 bytes -> 1.5 samples).
        let r1 = dec.push_bytes(&f1[..3], 1.0, &mut out);
        assert!(!r1.decoded_frame);
        assert_eq!(dec.pending_bytes(), 3);

        // Deliver remainder of f1 + full f2 + first 5 bytes of f3.
        // Backlog must skip f1 and decode f2, retaining 5 trailing bytes of f3.
        let mut batch = Vec::new();
        batch.extend_from_slice(&f1[3..]);
        batch.extend_from_slice(&f2);
        batch.extend_from_slice(&f3[..5]);

        let r2 = dec.push_bytes(&batch, 1.0, &mut out);
        assert!(r2.decoded_frame && r2.active);
        assert_eq!(out, [1.0, 0.0, 1.0, 0.0]);
        assert_eq!(dec.pending_bytes(), 5);

        // Complete f3.
        let r3 = dec.push_bytes(&f3[5..], 1.0, &mut out);
        assert!(r3.decoded_frame && r3.active);
        assert!((out[1] - 0.5).abs() < 1e-5);
        assert!((out[3] - 0.5).abs() < 1e-5);
        assert_eq!(out[0], 0.0);
        assert_eq!(out[2], 0.0);
        assert_eq!(dec.pending_bytes(), 0);
    }

    #[test]
    fn binary_decoder_drops_oversized_buffer() {
        let mut dec = FrameDecoder::new(4);
        let mut out = [0.0_f32; 4];
        let huge = vec![0xFFu8; MAX_AUDIO_BUFFER_BYTES + 16];
        let res = dec.push_bytes(&huge, 1.0, &mut out);
        assert!(!res.decoded_frame);
        assert_eq!(dec.pending_bytes(), 0);
    }

    #[test]
    fn read_fd_handles_nonblocking_pipe_and_disconnect_backoff() {
        let mut fds = [-1i32; 2];
        assert_eq!(
            unsafe { libc::pipe2(fds.as_mut_ptr(), libc::O_NONBLOCK | libc::O_CLOEXEC) },
            0
        );
        let read_fd = unsafe { OwnedFd::from_raw_fd(fds[0]) };
        let write_fd = unsafe { OwnedFd::from_raw_fd(fds[1]) };

        let mut mgr = CavaManager::with_config_path(4, env::temp_dir().join("unused_cava.conf"));

        assert_eq!(
            mgr.read_fd(read_fd.as_raw_fd(), 1.0),
            AudioReadEvent::WouldBlock
        );

        let frame = encode_frame(&[65_530, 0, 32_765, 0]);
        let written =
            unsafe { libc::write(write_fd.as_raw_fd(), frame.as_ptr().cast(), frame.len()) };
        assert_eq!(written as usize, frame.len());

        match mgr.read_fd(read_fd.as_raw_fd(), 1.0) {
            AudioReadEvent::Data(outcome) => {
                assert!(outcome.decoded_frame && outcome.active);
            }
            other => panic!("unexpected event: {other:?}"),
        }
        assert_eq!(mgr.target_data()[0], 1.0);
        assert!((mgr.target_data()[2] - 0.5).abs() < 1e-5);

        drop(write_fd);
        assert_eq!(
            mgr.read_fd(read_fd.as_raw_fd(), 1.0),
            AudioReadEvent::Disconnected
        );

        let d1 = mgr.handle_disconnect();
        assert_eq!(mgr.target_data(), &[0.0; 4]);
        assert_eq!(d1, Duration::from_millis(500));
        assert_eq!(next_backoff(7), Duration::from_secs(30));
        assert_eq!(next_backoff(20), Duration::from_secs(30));
    }
}
