use std::cell::UnsafeCell;
use std::env;
use std::ffi::{CStr, CString, c_char, c_int, c_void};
use std::os::fd::RawFd;
use std::os::unix::process::CommandExt;
use std::path::PathBuf;
use std::process::{Command, Stdio};
use std::sync::atomic::{AtomicBool, AtomicPtr, AtomicU32, AtomicU64, AtomicUsize, Ordering};
use std::thread;
use std::time::{Duration, Instant};

use crate::config::{Config, xdg_runtime_dir};
use crate::dsp::{AudioMode, DspParams, KeyAction, KeyClass, KeyEventMsg, PresetId, SynthEngine};
use crate::sample_pack::{PackTracker, SampleBank, load_soundpack};

const EVENT_RING_CAPACITY: usize = 128;
const EVENT_RING_MASK: usize = EVENT_RING_CAPACITY - 1;

const TELEMETRY_RING_CAPACITY: usize = 64;
const TELEMETRY_RING_MASK: usize = TELEMETRY_RING_CAPACITY - 1;

const RETIRE_RING_CAPACITY: usize = 16;
const RETIRE_RING_MASK: usize = RETIRE_RING_CAPACITY - 1;

/// Provenance-free sentinel address representing "no pending bank update".
/// Guaranteed never to collide with a valid `Box<SampleBank>` allocation (align >= 8)
/// or with `null_mut()` (which represents an explicit unload to procedural mode).
const NO_PENDING_BANK: *mut SampleBank = std::ptr::without_provenance_mut(1);
const _: () = assert!(std::mem::align_of::<SampleBank>() >= 2);

#[repr(C)]
struct DcPwHandle {
    _private: [u8; 0],
}

type DcPwProcessCb = unsafe extern "C" fn(*mut c_void, *mut f32, u32);
type DcPwRateCb = unsafe extern "C" fn(*mut c_void, u32);

unsafe extern "C" {
    fn dc_pw_create(
        app_name: *const c_char,
        sample_rate: u32,
        buffer_frames: u32,
        process_cb: DcPwProcessCb,
        rate_cb: DcPwRateCb,
        userdata: *mut c_void,
        err_out: *mut c_char,
        err_out_len: usize,
    ) -> *mut DcPwHandle;
    fn dc_pw_set_active(h: *mut DcPwHandle, active: bool) -> c_int;
    fn dc_pw_get_event_fd(h: *const DcPwHandle) -> c_int;
    fn dc_pw_get_state(h: *const DcPwHandle) -> c_int;
    fn dc_pw_get_negotiated_rate(h: *const DcPwHandle) -> u32;
    fn dc_pw_get_error(h: *mut DcPwHandle, buf: *mut c_char, len: usize);
    fn dc_pw_destroy(h: *mut DcPwHandle);
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum StreamState {
    Connecting,
    Ready,
    Streaming,
    Error,
    Disconnected,
}

impl StreamState {
    fn from_raw(raw: c_int) -> Self {
        match raw {
            0 => Self::Connecting,
            1 => Self::Ready,
            2 => Self::Streaming,
            4 => Self::Disconnected,
            _ => Self::Error,
        }
    }

    pub fn needs_reconnect(self) -> bool {
        matches!(self, Self::Error | Self::Disconnected)
    }
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub enum PackLoadStatus {
    ProceduralMode,
    Loaded {
        pack_name: String,
        unique_clips: usize,
        mapped_keys: usize,
        skipped_clips: usize,
        ram_bytes: usize,
    },
    FallbackToProcedural {
        pack_name: String,
        reason: String,
    },
}

impl PackLoadStatus {
    pub fn is_soundpack_active(&self) -> bool {
        matches!(self, Self::Loaded { .. })
    }
}

#[derive(Debug, Clone, Copy, Default)]
pub struct TelemetrySample {
    pub code: u16,
    pub is_release: bool,
    pub latency_us: u32,
}

#[derive(Clone, Copy)]
struct RetiredBankPtr(*mut SampleBank);

impl Default for RetiredBankPtr {
    fn default() -> Self {
        Self(std::ptr::null_mut())
    }
}

unsafe impl Send for RetiredBankPtr {}

#[repr(align(64))]
struct CachePadded<T>(T);

struct SpscRing<T: Copy, const N: usize> {
    head: CachePadded<AtomicUsize>,
    tail: CachePadded<AtomicUsize>,
    slots: [UnsafeCell<T>; N],
}

unsafe impl<T: Copy + Send, const N: usize> Sync for SpscRing<T, N> {}

impl<T: Copy + Default, const N: usize> SpscRing<T, N> {
    fn new() -> Self {
        Self {
            head: CachePadded(AtomicUsize::new(0)),
            tail: CachePadded(AtomicUsize::new(0)),
            slots: std::array::from_fn(|_| UnsafeCell::new(T::default())),
        }
    }

    #[inline]
    fn is_full(&self) -> bool {
        let head = self.head.0.load(Ordering::Relaxed);
        let tail = self.tail.0.load(Ordering::Acquire);
        head.wrapping_sub(tail) >= N
    }

    fn push(&self, item: T, mask: usize) -> bool {
        let head = self.head.0.load(Ordering::Relaxed);
        let next = head.wrapping_add(1);
        let tail = self.tail.0.load(Ordering::Acquire);
        if next.wrapping_sub(tail) > N {
            return false;
        }
        unsafe {
            *self.slots[head & mask].get() = item;
        }
        self.head.0.store(next, Ordering::Release);
        true
    }

    fn pop(&self, mask: usize) -> Option<T> {
        let tail = self.tail.0.load(Ordering::Relaxed);
        let head = self.head.0.load(Ordering::Acquire);
        if tail == head {
            return None;
        }
        let item = unsafe { *self.slots[tail & mask].get() };
        self.tail.0.store(tail.wrapping_add(1), Ordering::Release);
        Some(item)
    }
}

struct AtomicDspParams {
    seq: AtomicU64,
    mode: AtomicU32,
    preset: AtomicU32,
    volume: AtomicU32,
    max_voices: AtomicU32,
    stereo_width: AtomicU32,
    enable_key_release: AtomicU32,
    release_volume: AtomicU32,
    randomization: AtomicU32,
    stabilizer_depth: AtomicU32,
}

impl AtomicDspParams {
    fn new(params: DspParams) -> Self {
        Self {
            seq: AtomicU64::new(0),
            mode: AtomicU32::new(params.mode as u32),
            preset: AtomicU32::new(params.preset as u32),
            volume: AtomicU32::new(params.volume.to_bits()),
            max_voices: AtomicU32::new(params.max_voices as u32),
            stereo_width: AtomicU32::new(params.stereo_width.to_bits()),
            enable_key_release: AtomicU32::new(u32::from(params.enable_key_release)),
            release_volume: AtomicU32::new(params.release_volume.to_bits()),
            randomization: AtomicU32::new(params.randomization.to_bits()),
            stabilizer_depth: AtomicU32::new(params.stabilizer_depth.to_bits()),
        }
    }

    fn store(&self, params: DspParams) {
        let seq = self.seq.load(Ordering::Relaxed);
        self.seq.store(seq.wrapping_add(1), Ordering::Release);
        std::sync::atomic::fence(Ordering::SeqCst);
        self.mode.store(params.mode as u32, Ordering::Relaxed);
        self.preset.store(params.preset as u32, Ordering::Relaxed);
        self.volume.store(params.volume.to_bits(), Ordering::Relaxed);
        self.max_voices
            .store(params.max_voices as u32, Ordering::Relaxed);
        self.stereo_width
            .store(params.stereo_width.to_bits(), Ordering::Relaxed);
        self.enable_key_release
            .store(u32::from(params.enable_key_release), Ordering::Relaxed);
        self.release_volume
            .store(params.release_volume.to_bits(), Ordering::Relaxed);
        self.randomization
            .store(params.randomization.to_bits(), Ordering::Relaxed);
        self.stabilizer_depth
            .store(params.stabilizer_depth.to_bits(), Ordering::Relaxed);
        self.seq.store(seq.wrapping_add(2), Ordering::Release);
    }

    fn try_load_if_changed(&self, last_seen: &mut u64) -> Option<DspParams> {
        let seq1 = self.seq.load(Ordering::Acquire);
        if (seq1 & 1) != 0 || seq1 == *last_seen {
            return None;
        }
        let mode_raw = self.mode.load(Ordering::Relaxed);
        let preset_raw = self.preset.load(Ordering::Relaxed);
        let volume = f32::from_bits(self.volume.load(Ordering::Relaxed));
        let max_voices = self.max_voices.load(Ordering::Relaxed) as u8;
        let stereo_width = f32::from_bits(self.stereo_width.load(Ordering::Relaxed));
        let enable_key_release = self.enable_key_release.load(Ordering::Relaxed) != 0;
        let release_volume = f32::from_bits(self.release_volume.load(Ordering::Relaxed));
        let randomization = f32::from_bits(self.randomization.load(Ordering::Relaxed));
        let stabilizer_depth = f32::from_bits(self.stabilizer_depth.load(Ordering::Relaxed));

        std::sync::atomic::fence(Ordering::Acquire);
        let seq2 = self.seq.load(Ordering::Relaxed);
        if seq1 != seq2 {
            return None;
        }

        *last_seen = seq2;
        Some(DspParams {
            mode: AudioMode::from_index(mode_raw as usize),
            preset: PresetId::from_index(preset_raw as usize),
            volume,
            max_voices,
            stereo_width,
            enable_key_release,
            release_volume,
            randomization,
            stabilizer_depth,
        })
    }
}

struct AudioShared {
    events: SpscRing<KeyEventMsg, EVENT_RING_CAPACITY>,
    telemetry: SpscRing<TelemetrySample, TELEMETRY_RING_CAPACITY>,
    retired_banks: SpscRing<RetiredBankPtr, RETIRE_RING_CAPACITY>,
    pending_bank: AtomicPtr<SampleBank>,
    params: AtomicDspParams,
    negotiated_rate: AtomicU32,
    debug_enabled: AtomicBool,
    active_voices: AtomicUsize,
    last_param_seq: UnsafeCell<u64>,
    engine: UnsafeCell<SynthEngine>,
}

unsafe impl Sync for AudioShared {}

#[inline]
unsafe fn free_bank_ptr(ptr: *mut SampleBank) {
    if !ptr.is_null() && ptr != NO_PENDING_BANK {
        unsafe {
            drop(Box::from_raw(ptr));
        }
    }
}

pub fn monotonic_now_ns() -> u64 {
    let mut ts = libc::timespec {
        tv_sec: 0,
        tv_nsec: 0,
    };
    let rc = unsafe { libc::clock_gettime(libc::CLOCK_MONOTONIC, &mut ts) };
    if rc != 0 {
        return 0;
    }
    (ts.tv_sec as u64)
        .saturating_mul(1_000_000_000)
        .saturating_add(ts.tv_nsec as u64)
}

unsafe extern "C" fn rt_rate_callback(userdata: *mut c_void, negotiated_rate: u32) {
    if userdata.is_null() || negotiated_rate == 0 {
        return;
    }
    let shared = unsafe { &*(userdata as *const AudioShared) };
    shared
        .negotiated_rate
        .store(negotiated_rate, Ordering::Release);
}

unsafe extern "C" fn rt_process_callback(
    userdata: *mut c_void,
    out_interleaved: *mut f32,
    frames: u32,
) {
    if userdata.is_null() || out_interleaved.is_null() || frames == 0 {
        return;
    }
    let shared = unsafe { &*(userdata as *const AudioShared) };
    let engine = unsafe { &mut *shared.engine.get() };
    let last_seq = unsafe { &mut *shared.last_param_seq.get() };

    let rate = shared.negotiated_rate.load(Ordering::Acquire);
    if rate > 0 && (rate as f32 - engine.sample_rate()).abs() > 0.5 {
        engine.set_sample_rate(rate as f32);
    }

    // Cheap read-only Acquire check avoids exclusive cache-line RMW on normal callbacks.
    let peek = shared.pending_bank.load(Ordering::Acquire);
    if peek != NO_PENDING_BANK {
        let can_adopt = !engine.has_sample_bank() || !shared.retired_banks.is_full();
        if can_adopt {
            let incoming = shared.pending_bank.swap(NO_PENDING_BANK, Ordering::AcqRel);
            if incoming != NO_PENDING_BANK {
                let old = engine.install_sample_bank(incoming as *const SampleBank);
                if !old.is_null() {
                    let pushed = shared
                        .retired_banks
                        .push(RetiredBankPtr(old as *mut SampleBank), RETIRE_RING_MASK);
                    debug_assert!(pushed, "retired_banks capacity checked before swap");
                }
            }
        }
    }

    if let Some(updated) = shared.params.try_load_if_changed(last_seq) {
        engine.set_params(updated);
    }

    let debug = shared.debug_enabled.load(Ordering::Relaxed);
    let now_ns = if debug { monotonic_now_ns() } else { 0 };

    while let Some(msg) = shared.events.pop(EVENT_RING_MASK) {
        engine.trigger(msg);
        if debug && msg.timestamp_ns > 0 && now_ns >= msg.timestamp_ns {
            let latency_us = ((now_ns - msg.timestamp_ns) / 1_000).min(u32::MAX as u64) as u32;
            let sample = TelemetrySample {
                code: msg.code,
                is_release: matches!(msg.action, KeyAction::Release),
                latency_us,
            };
            let _ = shared.telemetry.push(sample, TELEMETRY_RING_MASK);
        }
    }

    let sample_count = (frames as usize).saturating_mul(2);
    let out_slice = unsafe { std::slice::from_raw_parts_mut(out_interleaved, sample_count) };
    engine.render(out_slice);
    shared
        .active_voices
        .store(engine.active_voice_count(), Ordering::Relaxed);
}

fn pipewire_socket_path() -> PathBuf {
    let remote = env::var("PIPEWIRE_REMOTE")
        .ok()
        .filter(|s| !s.trim().is_empty())
        .unwrap_or_else(|| "pipewire-0".to_owned());
    let remote_path = PathBuf::from(&remote);
    if remote_path.is_absolute() {
        return remote_path;
    }
    let base = env::var_os("PIPEWIRE_RUNTIME_DIR")
        .filter(|s| !s.is_empty())
        .map(PathBuf::from)
        .unwrap_or_else(xdg_runtime_dir);
    base.join(remote)
}

/// Best-effort one-time startup hint to nudge systemd user PipeWire services when
/// the local socket does not yet exist. Never called during daemon reconnect loops,
/// and never gates connection attempts if a custom remote is configured.
pub fn ensure_pipewire_available() {
    let socket = pipewire_socket_path();
    if socket.exists() {
        return;
    }

    let mut cmd = Command::new("systemctl");
    cmd.args([
        "--user",
        "--no-block",
        "start",
        "pipewire.socket",
        "pipewire.service",
        "wireplumber.service",
    ])
    .stdin(Stdio::null())
    .stdout(Stdio::null())
    .stderr(Stdio::null());

    // Restore default signal mask in child in case the daemon masked SIGINT/SIGTERM/SIGHUP.
    unsafe {
        cmd.pre_exec(|| {
            let mut empty: libc::sigset_t = std::mem::zeroed();
            libc::sigemptyset(&mut empty);
            libc::pthread_sigmask(libc::SIG_SETMASK, &empty, std::ptr::null_mut());
            Ok(())
        });
    }

    let _ = cmd.status();

    let deadline = Instant::now() + Duration::from_millis(1_000);
    while Instant::now() < deadline {
        if socket.exists() {
            return;
        }
        thread::sleep(Duration::from_millis(50));
    }
}

fn load_pack_for_config(cfg: &Config) -> (Option<Box<SampleBank>>, Option<PackTracker>, PackLoadStatus) {
    if cfg.audio_mode() == AudioMode::Procedural {
        return (None, None, PackLoadStatus::ProceduralMode);
    }

    let pack_name = cfg.audio.soundpack.clone();
    let pack_dir = match cfg.effective_soundpack_path() {
        Ok(p) => p,
        Err(reason) => {
            return (
                None,
                None,
                PackLoadStatus::FallbackToProcedural { pack_name, reason },
            );
        }
    };

    match load_soundpack(&pack_dir, &pack_name) {
        Ok(loaded) => {
            let status = PackLoadStatus::Loaded {
                pack_name,
                unique_clips: loaded.bank.unique_clip_count(),
                mapped_keys: loaded.bank.mapped_key_count(),
                skipped_clips: loaded.skipped_clips,
                ram_bytes: loaded.bank.approx_ram_bytes(),
            };
            (Some(loaded.bank), Some(loaded.tracker), status)
        }
        Err(reason) => (
            None,
            None,
            PackLoadStatus::FallbackToProcedural { pack_name, reason },
        ),
    }
}

pub struct AudioEngine {
    handle: *mut DcPwHandle,
    shared: *mut AudioShared,
    active: bool,
    pack_tracker: Option<PackTracker>,
    pack_status: PackLoadStatus,
}

impl AudioEngine {
    pub fn new(app_name: &str, cfg: &Config) -> Result<Self, String> {
        let params = cfg.to_dsp_params();
        let sample_rate = cfg.audio.sample_rate;
        let initial_rate = if sample_rate > 0 { sample_rate } else { 48_000 };
        let buffer_frames = cfg.audio.buffer_size;

        let (initial_bank, pack_tracker, pack_status) = load_pack_for_config(cfg);

        let mut synth = SynthEngine::new(initial_rate as f32, params);
        if let Some(bank) = initial_bank {
            let ptr = Box::into_raw(bank);
            let _ = synth.install_sample_bank(ptr as *const SampleBank);
        }

        let shared = Box::new(AudioShared {
            events: SpscRing::new(),
            telemetry: SpscRing::new(),
            retired_banks: SpscRing::new(),
            pending_bank: AtomicPtr::new(NO_PENDING_BANK),
            params: AtomicDspParams::new(params),
            negotiated_rate: AtomicU32::new(initial_rate),
            debug_enabled: AtomicBool::new(cfg.general.debug),
            active_voices: AtomicUsize::new(0),
            last_param_seq: UnsafeCell::new(0),
            engine: UnsafeCell::new(synth),
        });
        let shared_ptr = Box::into_raw(shared);

        let c_app = CString::new(app_name).unwrap_or_else(|_| CString::new("Dusky Click").unwrap());
        let mut err_buf = [0 as c_char; 256];

        let handle = unsafe {
            dc_pw_create(
                c_app.as_ptr(),
                sample_rate,
                buffer_frames,
                rt_process_callback,
                rt_rate_callback,
                shared_ptr as *mut c_void,
                err_buf.as_mut_ptr(),
                err_buf.len(),
            )
        };

        if handle.is_null() {
            unsafe {
                let shared_box = Box::from_raw(shared_ptr);
                let bank = (*shared_box.engine.get()).take_sample_bank();
                free_bank_ptr(bank as *mut SampleBank);
            }
            let detail = unsafe { CStr::from_ptr(err_buf.as_ptr()) }
                .to_string_lossy()
                .trim()
                .to_owned();
            return Err(if detail.is_empty() {
                "Failed to initialize PipeWire audio stream".to_owned()
            } else {
                format!("PipeWire error: {detail}")
            });
        }

        Ok(Self {
            handle,
            shared: shared_ptr,
            active: true,
            pack_tracker,
            pack_status,
        })
    }

    pub fn pack_status(&self) -> &PackLoadStatus {
        &self.pack_status
    }

    pub fn is_soundpack_active(&self) -> bool {
        self.pack_status.is_soundpack_active()
    }

    /// Reclaims any sample banks retired by the RT thread.
    /// Fast no-op (two atomic loads) when empty; always called off the RT thread.
    pub fn reclaim_retired(&self) {
        let shared = unsafe { &*self.shared };
        while let Some(RetiredBankPtr(ptr)) = shared.retired_banks.pop(RETIRE_RING_MASK) {
            unsafe {
                free_bank_ptr(ptr);
            }
        }
    }

    /// Publishes a new bank (or `null_mut()` to unload) into the lock-free handoff slot.
    /// Any previously unconsumed bank displaced from the slot is freed immediately here.
    fn publish_bank_ptr(&self, new_ptr: *mut SampleBank) {
        self.reclaim_retired();
        let shared = unsafe { &*self.shared };
        let displaced = shared.pending_bank.swap(new_ptr, Ordering::AcqRel);
        unsafe {
            free_bank_ptr(displaced);
        }
    }

    /// Updates runtime DSP parameters and debug flag without touching the active soundpack.
    pub fn update_params(&self, params: DspParams, debug: bool) {
        let shared = unsafe { &*self.shared };
        shared.params.store(params);
        shared.debug_enabled.store(debug, Ordering::Relaxed);
    }

    /// Synchronizes DSP parameters and (when needed) reloads or unloads the active soundpack
    /// off the RT thread using signature-gated stat checks.
    /// Returns `true` if the soundpack bank was reloaded or unloaded.
    pub fn apply_config(&mut self, cfg: &Config, check_pack_disk: bool) -> bool {
        self.reclaim_retired();
        let params = cfg.to_dsp_params();
        let debug = cfg.general.debug;

        if cfg.audio_mode() == AudioMode::Procedural {
            let had_pack = !matches!(self.pack_status, PackLoadStatus::ProceduralMode);
            self.pack_tracker = None;
            self.pack_status = PackLoadStatus::ProceduralMode;
            // Switch params to procedural BEFORE unloading the bank so RT never sees a gap.
            self.update_params(params, debug);
            if had_pack {
                self.publish_bank_ptr(std::ptr::null_mut());
            }
            return had_pack;
        }

        if check_pack_disk
            && matches!(self.pack_status, PackLoadStatus::Loaded { .. })
            && let (Some(tracker), Ok(pack_dir)) =
                (self.pack_tracker.as_ref(), cfg.effective_soundpack_path())
            && tracker.is_unchanged(&pack_dir, &cfg.audio.soundpack)
        {
            self.update_params(params, debug);
            return false;
        }

        if !check_pack_disk && !matches!(self.pack_status, PackLoadStatus::ProceduralMode) {
            self.update_params(params, debug);
            return false;
        }

        let (bank_opt, tracker_opt, new_status) = load_pack_for_config(cfg);
        self.pack_tracker = tracker_opt;
        self.pack_status = new_status;

        match bank_opt {
            Some(bank) => {
                // Publish bank BEFORE updating params so RT has the bank ready immediately.
                self.publish_bank_ptr(Box::into_raw(bank));
                self.update_params(params, debug);
            }
            None => {
                // Switch to procedural fallback cleanly before unloading any old bank.
                self.update_params(params, debug);
                self.publish_bank_ptr(std::ptr::null_mut());
            }
        }
        true
    }

    pub fn trigger(&self, msg: KeyEventMsg) -> bool {
        let shared = unsafe { &*self.shared };
        shared.events.push(msg, EVENT_RING_MASK)
    }

    pub fn trigger_preview(&self, code: u16, class: KeyClass, action: KeyAction) {
        let msg = KeyEventMsg {
            code,
            action,
            class,
            timestamp_ns: 0,
        };
        let _ = self.trigger(msg);
    }

    pub fn set_active(&mut self, active: bool) -> Result<(), String> {
        if self.active == active {
            return Ok(());
        }
        let rc = unsafe { dc_pw_set_active(self.handle, active) };
        if rc < 0 {
            return Err(format!("pw_stream_set_active({active}) failed: code {rc}"));
        }
        self.active = active;
        Ok(())
    }

    pub fn is_active(&self) -> bool {
        self.active
    }

    pub fn event_fd(&self) -> RawFd {
        unsafe { dc_pw_get_event_fd(self.handle) }
    }

    pub fn drain_event_fd(&self) {
        let fd = self.event_fd();
        if fd < 0 {
            return;
        }
        let mut val: u64 = 0;
        loop {
            let n = unsafe {
                libc::read(
                    fd,
                    (&mut val as *mut u64).cast::<c_void>(),
                    std::mem::size_of::<u64>(),
                )
            };
            if n <= 0 {
                break;
            }
        }
    }

    pub fn state(&self) -> StreamState {
        StreamState::from_raw(unsafe { dc_pw_get_state(self.handle) })
    }

    pub fn last_error(&self) -> String {
        let mut buf = [0 as c_char; 256];
        unsafe {
            dc_pw_get_error(self.handle, buf.as_mut_ptr(), buf.len());
            CStr::from_ptr(buf.as_ptr())
                .to_string_lossy()
                .trim()
                .to_owned()
        }
    }

    pub fn negotiated_rate(&self) -> u32 {
        unsafe { dc_pw_get_negotiated_rate(self.handle) }
    }

    pub fn active_voices(&self) -> usize {
        let shared = unsafe { &*self.shared };
        shared.active_voices.load(Ordering::Relaxed)
    }

    pub fn drain_telemetry(&self, out: &mut Vec<TelemetrySample>) {
        out.clear();
        let shared = unsafe { &*self.shared };
        while let Some(sample) = shared.telemetry.pop(TELEMETRY_RING_MASK) {
            out.push(sample);
        }
    }
}

impl Drop for AudioEngine {
    fn drop(&mut self) {
        // 1. Destroy PipeWire handle first so the RT thread is completely stopped and joined.
        if !self.handle.is_null() {
            unsafe {
                dc_pw_destroy(self.handle);
            }
            self.handle = std::ptr::null_mut();
        }
        // 2. Reclaim every retired, pending, and active SampleBank off the RT thread.
        if !self.shared.is_null() {
            unsafe {
                let shared_box = Box::from_raw(self.shared);
                while let Some(RetiredBankPtr(ptr)) =
                    shared_box.retired_banks.pop(RETIRE_RING_MASK)
                {
                    free_bank_ptr(ptr);
                }
                let pending = shared_box
                    .pending_bank
                    .swap(NO_PENDING_BANK, Ordering::AcqRel);
                free_bank_ptr(pending);

                let active = (*shared_box.engine.get()).take_sample_bank();
                free_bank_ptr(active as *mut SampleBank);
            }
            self.shared = std::ptr::null_mut();
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn atomic_dsp_params_seqlock_propagates_mode_and_fields() {
        let initial = DspParams::default();
        let atomic = AtomicDspParams::new(initial);
        let mut last_seq = 0;

        assert!(atomic.try_load_if_changed(&mut last_seq).is_none());

        let updated = DspParams {
            mode: AudioMode::Procedural,
            preset: PresetId::Typewriter,
            volume: 1.10,
            max_voices: 16,
            stereo_width: 0.65,
            enable_key_release: false,
            release_volume: 0.25,
            randomization: 0.20,
            stabilizer_depth: 1.30,
        };
        atomic.store(updated);

        let loaded = atomic
            .try_load_if_changed(&mut last_seq)
            .expect("seqlock should yield updated params");
        assert_eq!(loaded, updated);
        assert!(atomic.try_load_if_changed(&mut last_seq).is_none());
    }

    #[test]
    fn spsc_ring_respects_full_guard_and_fifo_order() {
        let ring: SpscRing<u32, 4> = SpscRing::new();
        let mask = 3;
        assert!(!ring.is_full());
        for i in 0..4u32 {
            assert!(ring.push(i + 10, mask));
        }
        assert!(ring.is_full());
        assert!(!ring.push(99, mask));

        for i in 0..4u32 {
            assert_eq!(ring.pop(mask), Some(i + 10));
        }
        assert!(!ring.is_full());
        assert_eq!(ring.pop(mask), None);
    }

    #[test]
    fn sentinel_pointer_is_distinct_from_null_and_heap_allocations() {
        assert!(!NO_PENDING_BANK.is_null());
        let bank = Box::new(SampleBank {
            pack_name: "check".into(),
            clips: Vec::new().into_boxed_slice(),
            mappings: [crate::sample_pack::UNMAPPED_CLIP; crate::sample_pack::EVDEV_TABLE_LEN],
            defaults: Vec::new().into_boxed_slice(),
        });
        let raw = Box::into_raw(bank);
        assert_ne!(raw, NO_PENDING_BANK);
        assert!(!raw.is_null());
        unsafe {
            free_bank_ptr(raw);
        }
    }
}
