use std::collections::HashMap;
use std::ffi::{CStr, CString, c_char, c_int, c_void};
use std::fs;
use std::io;
use std::os::fd::RawFd;
use std::path::{Path, PathBuf};
use std::time::{Duration, Instant};

use crate::audio::{AudioEngine, TelemetrySample, monotonic_now_ns};
use crate::config::Config;
use crate::dsp::{KeyAction, KeyEventMsg, classify_keycode};

pub const EV_KEY: u16 = 0x01;
pub const EV_REL: u16 = 0x02;
pub const EV_ABS: u16 = 0x03;

const REL_X: usize = 0x00;
const REL_Y: usize = 0x01;
const ABS_MT_POSITION_X: usize = 0x35;

pub const BTN_LEFT: usize = 0x110;
const BTN_TASK: usize = 0x117;
const BTN_JOYSTICK: usize = 0x120;
pub const BTN_GAMEPAD: usize = 0x130;
const BTN_TOOL_FINGER: usize = 0x145;
const BTN_WHEEL_END: usize = 0x15f;

const EV_MAX: usize = 0x1f;
const KEY_MAX: usize = 0x2ff;
const REL_MAX: usize = 0x0f;
const ABS_MAX: usize = 0x3f;

const TOKEN_SIGNAL: u64 = 1;
const TOKEN_UDEV: u64 = 2;
const TOKEN_AUDIO: u64 = 3;
const TOKEN_DEV_BASE: u64 = 1024;

#[repr(C)]
struct Udev {
    _private: [u8; 0],
}

#[repr(C)]
struct UdevEnumerate {
    _private: [u8; 0],
}

#[repr(C)]
struct UdevListEntry {
    _private: [u8; 0],
}

#[repr(C)]
struct UdevDevice {
    _private: [u8; 0],
}

#[repr(C)]
struct UdevMonitor {
    _private: [u8; 0],
}

unsafe extern "C" {
    fn udev_new() -> *mut Udev;
    fn udev_unref(udev: *mut Udev) -> *mut Udev;

    fn udev_enumerate_new(udev: *mut Udev) -> *mut UdevEnumerate;
    fn udev_enumerate_add_match_subsystem(
        udev_enumerate: *mut UdevEnumerate,
        subsystem: *const c_char,
    ) -> c_int;
    fn udev_enumerate_scan_devices(udev_enumerate: *mut UdevEnumerate) -> c_int;
    fn udev_enumerate_get_list_entry(udev_enumerate: *mut UdevEnumerate) -> *mut UdevListEntry;
    fn udev_enumerate_unref(udev_enumerate: *mut UdevEnumerate) -> *mut UdevEnumerate;

    fn udev_list_entry_get_next(list_entry: *mut UdevListEntry) -> *mut UdevListEntry;
    fn udev_list_entry_get_name(list_entry: *mut UdevListEntry) -> *const c_char;

    fn udev_device_new_from_syspath(udev: *mut Udev, syspath: *const c_char) -> *mut UdevDevice;
    fn udev_device_new_from_devnum(
        udev: *mut Udev,
        dev_type: c_char,
        devnum: libc::dev_t,
    ) -> *mut UdevDevice;
    fn udev_device_get_devnode(udev_device: *mut UdevDevice) -> *const c_char;
    fn udev_device_get_action(udev_device: *mut UdevDevice) -> *const c_char;
    fn udev_device_get_property_value(
        udev_device: *mut UdevDevice,
        key: *const c_char,
    ) -> *const c_char;
    fn udev_device_unref(udev_device: *mut UdevDevice) -> *mut UdevDevice;

    fn udev_monitor_new_from_netlink(udev: *mut Udev, name: *const c_char) -> *mut UdevMonitor;
    fn udev_monitor_filter_add_match_subsystem_devtype(
        udev_monitor: *mut UdevMonitor,
        subsystem: *const c_char,
        devtype: *const c_char,
    ) -> c_int;
    fn udev_monitor_enable_receiving(udev_monitor: *mut UdevMonitor) -> c_int;
    fn udev_monitor_get_fd(udev_monitor: *mut UdevMonitor) -> c_int;
    fn udev_monitor_receive_device(udev_monitor: *mut UdevMonitor) -> *mut UdevDevice;
    fn udev_monitor_unref(udev_monitor: *mut UdevMonitor) -> *mut UdevMonitor;
}

#[repr(C)]
#[derive(Clone, Copy)]
struct InputEvent {
    tv_sec: libc::time_t,
    tv_usec: libc::suseconds_t,
    type_: u16,
    code: u16,
    value: i32,
}

const fn ioc_read(ty: u8, nr: u8, size: usize) -> libc::Ioctl {
    (2 as libc::Ioctl) << 30
        | ((size as libc::Ioctl) << 16)
        | ((ty as libc::Ioctl) << 8)
        | (nr as libc::Ioctl)
}

#[inline]
fn test_bit(bits: &[u8], bit: usize) -> bool {
    let idx = bit / 8;
    idx < bits.len() && (bits[idx] & (1u8 << (bit % 8))) != 0
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum TouchpadSource {
    Udev,
    Capability,
}

impl TouchpadSource {
    pub fn as_str(self) -> &'static str {
        match self {
            Self::Udev => "udev",
            Self::Capability => "capability",
        }
    }
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub enum FilterOutcome {
    Monitored,
    IgnoredNoEvKey,
    FilteredKeyword(String),
    FilteredTouchpad(TouchpadSource),
    FilteredMouse,
}

#[derive(Debug, Clone)]
pub struct InspectedDevice {
    pub path: String,
    pub name: String,
    pub inode: u64,
    pub is_touchpad: bool,
    pub is_keyboard: bool,
    pub is_mouse: bool,
    pub is_gamepad: bool,
    pub has_any_key: bool,
    pub has_btn_left: bool,
    pub has_ev_abs: bool,
    pub outcome: FilterOutcome,
}

struct UdevContext {
    raw: *mut Udev,
}

impl UdevContext {
    fn new() -> Result<Self, String> {
        let raw = unsafe { udev_new() };
        if raw.is_null() {
            return Err("libudev udev_new() failed".to_owned());
        }
        Ok(Self { raw })
    }

    fn query_udev_touchpad_tag(&self, rdev: libc::dev_t) -> Option<bool> {
        let dev = unsafe { udev_device_new_from_devnum(self.raw, b'c' as c_char, rdev) };
        if dev.is_null() {
            return None;
        }
        let res = unsafe {
            let tp = udev_device_get_property_value(dev, c"ID_INPUT_TOUCHPAD".as_ptr());
            if !tp.is_null() && CStr::from_ptr(tp).to_bytes() == b"1" {
                Some(true)
            } else {
                let ts = udev_device_get_property_value(dev, c"ID_INPUT_TOUCHSCREEN".as_ptr());
                if !ts.is_null() && CStr::from_ptr(ts).to_bytes() == b"1" {
                    Some(false)
                } else {
                    None
                }
            }
        };
        unsafe {
            udev_device_unref(dev);
        }
        res
    }

    fn enumerate_event_nodes(&self) -> Vec<String> {
        let mut nodes = Vec::new();
        let en = unsafe { udev_enumerate_new(self.raw) };
        if en.is_null() {
            return fallback_list_event_nodes();
        }
        unsafe {
            udev_enumerate_add_match_subsystem(en, c"input".as_ptr());
            udev_enumerate_scan_devices(en);
            let mut entry = udev_enumerate_get_list_entry(en);
            while !entry.is_null() {
                let syspath = udev_list_entry_get_name(entry);
                if !syspath.is_null() {
                    let dev = udev_device_new_from_syspath(self.raw, syspath);
                    if !dev.is_null() {
                        let node_ptr = udev_device_get_devnode(dev);
                        if !node_ptr.is_null() {
                            let node = CStr::from_ptr(node_ptr).to_string_lossy();
                            if is_event_node(&node) {
                                nodes.push(node.into_owned());
                            }
                        }
                        udev_device_unref(dev);
                    }
                }
                entry = udev_list_entry_get_next(entry);
            }
            udev_enumerate_unref(en);
        }
        nodes.sort();
        nodes.dedup();
        nodes
    }

    fn create_monitor(&self) -> Result<UdevMonitorHandle, String> {
        let mon = unsafe { udev_monitor_new_from_netlink(self.raw, c"udev".as_ptr()) };
        if mon.is_null() {
            return Err("udev_monitor_new_from_netlink(udev) failed".to_owned());
        }
        let rc_filter = unsafe {
            udev_monitor_filter_add_match_subsystem_devtype(
                mon,
                c"input".as_ptr(),
                std::ptr::null(),
            )
        };
        if rc_filter < 0 {
            unsafe {
                udev_monitor_unref(mon);
            }
            return Err(format!("udev monitor filter failed: {rc_filter}"));
        }
        let rc_enable = unsafe { udev_monitor_enable_receiving(mon) };
        if rc_enable < 0 {
            unsafe {
                udev_monitor_unref(mon);
            }
            return Err(format!("udev monitor enable_receiving failed: {rc_enable}"));
        }
        let fd = unsafe { udev_monitor_get_fd(mon) };
        if fd < 0 {
            unsafe {
                udev_monitor_unref(mon);
            }
            return Err("udev monitor returned invalid fd".to_owned());
        }
        // Ensure non-blocking and CLOEXEC on the monitor fd.
        unsafe {
            let flags = libc::fcntl(fd, libc::F_GETFL);
            if flags >= 0 {
                libc::fcntl(fd, libc::F_SETFL, flags | libc::O_NONBLOCK);
            }
            let fd_flags = libc::fcntl(fd, libc::F_GETFD);
            if fd_flags >= 0 {
                libc::fcntl(fd, libc::F_SETFD, fd_flags | libc::FD_CLOEXEC);
            }
        }
        Ok(UdevMonitorHandle { raw: mon, fd })
    }
}

impl Drop for UdevContext {
    fn drop(&mut self) {
        if !self.raw.is_null() {
            unsafe {
                udev_unref(self.raw);
            }
            self.raw = std::ptr::null_mut();
        }
    }
}

struct UdevMonitorHandle {
    raw: *mut UdevMonitor,
    fd: RawFd,
}

impl UdevMonitorHandle {
    fn fd(&self) -> RawFd {
        self.fd
    }

    fn receive_event(&self) -> Option<(String, String)> {
        let dev = unsafe { udev_monitor_receive_device(self.raw) };
        if dev.is_null() {
            return None;
        }
        let result = unsafe {
            let node_ptr = udev_device_get_devnode(dev);
            let act_ptr = udev_device_get_action(dev);
            if node_ptr.is_null() || act_ptr.is_null() {
                None
            } else {
                let node = CStr::from_ptr(node_ptr).to_string_lossy().into_owned();
                let action = CStr::from_ptr(act_ptr).to_string_lossy().into_owned();
                if is_event_node(&node) {
                    Some((action, node))
                } else {
                    None
                }
            }
        };
        unsafe {
            udev_device_unref(dev);
        }
        result
    }
}

impl Drop for UdevMonitorHandle {
    fn drop(&mut self) {
        if !self.raw.is_null() {
            unsafe {
                udev_monitor_unref(self.raw);
            }
            self.raw = std::ptr::null_mut();
        }
    }
}

fn is_event_node(path: &str) -> bool {
    let Some(base) = path.strip_prefix("/dev/input/event") else {
        return false;
    };
    !base.is_empty() && base.bytes().all(|b| b.is_ascii_digit())
}

fn fallback_list_event_nodes() -> Vec<String> {
    let mut nodes = Vec::new();
    if let Ok(entries) = fs::read_dir("/dev/input") {
        for entry in entries.flatten() {
            let path = entry.path().to_string_lossy().into_owned();
            if is_event_node(&path) {
                nodes.push(path);
            }
        }
    }
    nodes.sort();
    nodes
}

fn open_evdev_readonly(path: &str) -> Result<RawFd, io::Error> {
    let c_path = CString::new(path)
        .map_err(|_| io::Error::new(io::ErrorKind::InvalidInput, "invalid device path"))?;
    let fd = unsafe {
        libc::open(
            c_path.as_ptr(),
            libc::O_RDONLY | libc::O_NONBLOCK | libc::O_CLOEXEC,
        )
    };
    if fd < 0 {
        Err(io::Error::last_os_error())
    } else {
        Ok(fd)
    }
}

fn probe_open_fd(
    fd: RawFd,
    path: &str,
    udev: &UdevContext,
    cfg: &Config,
) -> Result<InspectedDevice, io::Error> {
    let mut st: libc::stat = unsafe { std::mem::zeroed() };
    if unsafe { libc::fstat(fd, &mut st) } != 0 {
        return Err(io::Error::last_os_error());
    }

    let mut name_buf = [0u8; 256];
    let name_rc = unsafe {
        libc::ioctl(
            fd,
            ioc_read(b'E', 0x06, name_buf.len()),
            name_buf.as_mut_ptr(),
        )
    };
    let name = if name_rc >= 0 {
        let end = name_buf
            .iter()
            .position(|&b| b == 0)
            .unwrap_or(name_buf.len());
        let text = String::from_utf8_lossy(&name_buf[..end]).trim().to_owned();
        if text.is_empty() {
            "<unnamed>".to_owned()
        } else {
            text
        }
    } else {
        "<unnamed>".to_owned()
    };

    let mut ev_bits = [0u8; (EV_MAX / 8) + 1];
    let mut key_bits = [0u8; (KEY_MAX / 8) + 1];
    let mut rel_bits = [0u8; (REL_MAX / 8) + 1];
    let mut abs_bits = [0u8; (ABS_MAX / 8) + 1];

    unsafe {
        let _ = libc::ioctl(
            fd,
            ioc_read(b'E', 0x20, ev_bits.len()),
            ev_bits.as_mut_ptr(),
        );
    }

    let has_ev_key = test_bit(&ev_bits, EV_KEY as usize);
    let has_ev_rel = test_bit(&ev_bits, EV_REL as usize);
    let has_ev_abs = test_bit(&ev_bits, EV_ABS as usize);

    if has_ev_key {
        unsafe {
            let _ = libc::ioctl(
                fd,
                ioc_read(b'E', 0x20 + EV_KEY as u8, key_bits.len()),
                key_bits.as_mut_ptr(),
            );
        }
    }
    if has_ev_rel {
        unsafe {
            let _ = libc::ioctl(
                fd,
                ioc_read(b'E', 0x20 + EV_REL as u8, rel_bits.len()),
                rel_bits.as_mut_ptr(),
            );
        }
    }
    if has_ev_abs {
        unsafe {
            let _ = libc::ioctl(
                fd,
                ioc_read(b'E', 0x20 + EV_ABS as u8, abs_bits.len()),
                abs_bits.as_mut_ptr(),
            );
        }
    }

    let (is_touchpad, touchpad_source) = match udev.query_udev_touchpad_tag(st.st_rdev) {
        Some(true) => (true, Some(TouchpadSource::Udev)),
        Some(false) => (false, None),
        None => {
            if has_ev_abs
                && has_ev_key
                && test_bit(&abs_bits, ABS_MT_POSITION_X)
                && test_bit(&key_bits, BTN_TOOL_FINGER)
            {
                (true, Some(TouchpadSource::Capability))
            } else {
                (false, None)
            }
        }
    };

    let mut std_kb_keys = 0usize;
    if has_ev_key {
        for code in 1..=83usize {
            if test_bit(&key_bits, code) {
                std_kb_keys += 1;
            }
        }
        if test_bit(&key_bits, 87) {
            std_kb_keys += 1;
        }
        if test_bit(&key_bits, 88) {
            std_kb_keys += 1;
        }
    }

    let is_keyboard = std_kb_keys >= 20;
    let is_mouse =
        has_ev_rel && test_bit(&rel_bits, REL_X) && test_bit(&rel_bits, REL_Y) && !is_touchpad;
    let is_gamepad = has_ev_key && (BTN_GAMEPAD..BTN_GAMEPAD + 16).any(|c| test_bit(&key_bits, c));
    let has_btn_left = has_ev_key && test_bit(&key_bits, BTN_LEFT);
    let has_mouse_buttons =
        has_ev_key && (BTN_LEFT..=BTN_TASK).any(|c| test_bit(&key_bits, c));
    let has_any_key = has_ev_key && key_bits.iter().any(|&b| b != 0);

    let outcome = evaluate_filter(
        &name,
        has_ev_key,
        is_touchpad,
        touchpad_source,
        is_keyboard,
        is_mouse,
        has_mouse_buttons,
        cfg,
    );

    Ok(InspectedDevice {
        path: path.to_owned(),
        name,
        inode: st.st_ino,
        is_touchpad,
        is_keyboard,
        is_mouse,
        is_gamepad,
        has_any_key,
        has_btn_left,
        has_ev_abs,
        outcome,
    })
}

#[allow(clippy::too_many_arguments)]
fn evaluate_filter(
    name: &str,
    has_ev_key: bool,
    is_touchpad: bool,
    touchpad_source: Option<TouchpadSource>,
    is_keyboard: bool,
    is_mouse: bool,
    has_mouse_buttons: bool,
    cfg: &Config,
) -> FilterOutcome {
    if !has_ev_key {
        return FilterOutcome::IgnoredNoEvKey;
    }

    if !cfg.devices.enable_trackpad_sounds {
        let name_lower = name.to_lowercase();
        for kw in &cfg.devices.excluded_keywords {
            let kw_lower = kw.to_lowercase();
            if !kw_lower.is_empty() && name_lower.contains(&kw_lower) {
                return FilterOutcome::FilteredKeyword(kw.clone());
            }
        }
        if cfg.devices.auto_detect_touchpads && is_touchpad {
            return FilterOutcome::FilteredTouchpad(
                touchpad_source.unwrap_or(TouchpadSource::Capability),
            );
        }
    }

    if !cfg.devices.enable_mouse_sounds && !is_keyboard && (is_mouse || has_mouse_buttons) {
        return FilterOutcome::FilteredMouse;
    }

    FilterOutcome::Monitored
}

#[inline]
pub fn should_emit_keycode(code: u16, is_touchpad: bool, cfg: &Config) -> bool {
    let c = code as usize;
    // Unconditionally suppress joystick/gamepad/digitizer/touch/stylus/wheel/dpad codes.
    if (BTN_JOYSTICK..=BTN_WHEEL_END).contains(&c)
        || (0x220..=0x223).contains(&c)
        || (0x2c0..=0x2e7).contains(&c)
    {
        return false;
    }
    // Mouse buttons (BTN_LEFT..=BTN_TASK)
    if (BTN_LEFT..=BTN_TASK).contains(&c) {
        return cfg.devices.enable_mouse_sounds
            || (is_touchpad && cfg.devices.enable_trackpad_sounds);
    }
    c > 0 && c <= KEY_MAX
}

pub fn inspect_all_devices(cfg: &Config) -> Result<Vec<InspectedDevice>, String> {
    let udev = UdevContext::new()?;
    let nodes = udev.enumerate_event_nodes();
    let mut devices = Vec::with_capacity(nodes.len());

    for path in nodes {
        let Ok(fd) = open_evdev_readonly(&path) else {
            continue;
        };
        let probed = probe_open_fd(fd, &path, &udev, cfg);
        unsafe {
            libc::close(fd);
        }
        if let Ok(info) = probed {
            devices.push(info);
        }
    }

    devices.sort_by_key(|d| {
        Path::new(&d.path)
            .file_name()
            .and_then(|s| s.to_str())
            .and_then(|s| s.strip_prefix("event"))
            .and_then(|n| n.parse::<u32>().ok())
            .unwrap_or(u32::MAX)
    });

    Ok(devices)
}

struct TrackedDevice {
    fd: RawFd,
    path: String,
    name: String,
    inode: u64,
    is_touchpad: bool,
}

impl Drop for TrackedDevice {
    fn drop(&mut self) {
        if self.fd >= 0 {
            unsafe {
                libc::close(self.fd);
            }
            self.fd = -1;
        }
    }
}

fn epoll_add(epfd: RawFd, fd: RawFd, token: u64) -> Result<(), String> {
    let mut ev = libc::epoll_event {
        events: libc::EPOLLIN as u32,
        u64: token,
    };
    let rc = unsafe { libc::epoll_ctl(epfd, libc::EPOLL_CTL_ADD, fd, &mut ev) };
    if rc < 0 {
        Err(format!(
            "epoll_ctl ADD fd={fd} failed: {}",
            io::Error::last_os_error()
        ))
    } else {
        Ok(())
    }
}

fn epoll_del(epfd: RawFd, fd: RawFd) {
    if fd >= 0 {
        unsafe {
            libc::epoll_ctl(epfd, libc::EPOLL_CTL_DEL, fd, std::ptr::null_mut());
        }
    }
}

fn block_and_create_signalfd() -> Result<RawFd, String> {
    let mut mask: libc::sigset_t = unsafe { std::mem::zeroed() };
    unsafe {
        libc::sigemptyset(&mut mask);
        libc::sigaddset(&mut mask, libc::SIGINT);
        libc::sigaddset(&mut mask, libc::SIGTERM);
        libc::sigaddset(&mut mask, libc::SIGHUP);
        let rc = libc::pthread_sigmask(libc::SIG_BLOCK, &mask, std::ptr::null_mut());
        if rc != 0 {
            return Err(format!("pthread_sigmask failed: code {rc}"));
        }
    }
    let sfd = unsafe { libc::signalfd(-1, &mask, libc::SFD_NONBLOCK | libc::SFD_CLOEXEC) };
    if sfd < 0 {
        return Err(format!(
            "signalfd failed: {}",
            io::Error::last_os_error()
        ));
    }
    Ok(sfd)
}

fn send_ready_status(ready_fd: &mut Option<RawFd>, msg: &str) {
    if let Some(fd) = ready_fd.take() {
        let bytes = msg.as_bytes();
        let _ = unsafe { libc::write(fd, bytes.as_ptr().cast::<c_void>(), bytes.len()) };
        unsafe {
            libc::close(fd);
        }
    }
}

struct FdCloser(RawFd);
impl Drop for FdCloser {
    fn drop(&mut self) {
        if self.0 >= 0 {
            unsafe {
                libc::close(self.0);
            }
        }
    }
}

fn remove_device_by_fd(
    epfd: RawFd,
    by_fd: &mut HashMap<RawFd, TrackedDevice>,
    by_path: &mut HashMap<String, RawFd>,
    fd: RawFd,
    verbose: bool,
) {
    epoll_del(epfd, fd);
    if let Some(dev) = by_fd.remove(&fd) {
        by_path.remove(&dev.path);
        if verbose {
            println!("[-] Disconnected: {} ({})", dev.name, dev.path);
        }
    }
}

fn remove_device_by_path(
    epfd: RawFd,
    by_fd: &mut HashMap<RawFd, TrackedDevice>,
    by_path: &mut HashMap<String, RawFd>,
    path: &str,
    verbose: bool,
) {
    if let Some(fd) = by_path.remove(path) {
        epoll_del(epfd, fd);
        if let Some(dev) = by_fd.remove(&fd)
            && verbose
        {
            println!("[-] Disconnected: {} ({})", dev.name, dev.path);
        }
    }
}

#[allow(clippy::too_many_arguments)]
fn try_attach_node(
    epfd: RawFd,
    path: &str,
    udev: &UdevContext,
    cfg: &Config,
    by_fd: &mut HashMap<RawFd, TrackedDevice>,
    by_path: &mut HashMap<String, RawFd>,
    verbose: bool,
) -> Result<bool, io::ErrorKind> {
    let fd = match open_evdev_readonly(path) {
        Ok(fd) => fd,
        Err(err) => return Err(err.kind()),
    };

    let info = match probe_open_fd(fd, path, udev, cfg) {
        Ok(info) => info,
        Err(err) => {
            unsafe {
                libc::close(fd);
            }
            return Err(err.kind());
        }
    };

    if let Some(&existing_fd) = by_path.get(path) {
        if let Some(existing) = by_fd.get(&existing_fd)
            && existing.inode == info.inode
        {
            unsafe {
                libc::close(fd);
            }
            if !matches!(info.outcome, FilterOutcome::Monitored) {
                remove_device_by_path(epfd, by_fd, by_path, path, verbose);
            }
            return Ok(false);
        }
        remove_device_by_path(epfd, by_fd, by_path, path, verbose);
    }

    match &info.outcome {
        FilterOutcome::Monitored => {
            if let Err(err) = epoll_add(epfd, fd, TOKEN_DEV_BASE + fd as u64) {
                if verbose {
                    eprintln!("[WARN] {err}");
                }
                unsafe {
                    libc::close(fd);
                }
                return Ok(false);
            }
            if verbose {
                println!("[+] Connected: {} ({})", info.name, info.path);
            }
            by_path.insert(info.path.clone(), fd);
            by_fd.insert(
                fd,
                TrackedDevice {
                    fd,
                    path: info.path,
                    name: info.name,
                    inode: info.inode,
                    is_touchpad: info.is_touchpad,
                },
            );
            Ok(true)
        }
        FilterOutcome::FilteredKeyword(kw) => {
            if verbose {
                println!("[~] Skipped: {} ({}) [keyword: {kw}]", info.name, info.path);
            }
            unsafe {
                libc::close(fd);
            }
            Ok(false)
        }
        FilterOutcome::FilteredTouchpad(src) => {
            if verbose {
                println!(
                    "[~] Skipped: {} ({}) [{} touchpad]",
                    info.name,
                    info.path,
                    src.as_str()
                );
            }
            unsafe {
                libc::close(fd);
            }
            Ok(false)
        }
        FilterOutcome::FilteredMouse => {
            if verbose {
                println!("[~] Skipped: {} ({}) [mouse disabled]", info.name, info.path);
            }
            unsafe {
                libc::close(fd);
            }
            Ok(false)
        }
        FilterOutcome::IgnoredNoEvKey => {
            unsafe {
                libc::close(fd);
            }
            Ok(false)
        }
    }
}

fn rescan_devices(
    epfd: RawFd,
    udev: &UdevContext,
    cfg: &Config,
    by_fd: &mut HashMap<RawFd, TrackedDevice>,
    by_path: &mut HashMap<String, RawFd>,
    verbose: bool,
) -> (usize, usize) {
    let nodes = udev.enumerate_event_nodes();
    let mut eacces_count = 0usize;

    // Re-evaluate already tracked devices first so newly excluded ones detach cleanly.
    let existing_paths: Vec<String> = by_path.keys().cloned().collect();
    for path in existing_paths {
        if let Some(&fd) = by_path.get(&path) {
            match probe_open_fd(fd, &path, udev, cfg) {
                Ok(info) if matches!(info.outcome, FilterOutcome::Monitored) => {
                    if let Some(dev) = by_fd.get_mut(&fd) {
                        dev.is_touchpad = info.is_touchpad;
                    }
                }
                _ => {
                    remove_device_by_path(epfd, by_fd, by_path, &path, verbose);
                }
            }
        }
    }

    for path in &nodes {
        if let Err(io::ErrorKind::PermissionDenied) =
            try_attach_node(epfd, path, udev, cfg, by_fd, by_path, verbose)
        {
            eacces_count += 1;
        }
    }

    (by_fd.len(), if nodes.is_empty() { 0 } else { eacces_count })
}

pub fn run_daemon(
    config_path: &Path,
    debug_override: bool,
    mut ready_fd: Option<RawFd>,
) -> Result<(), String> {
    let verbose = ready_fd.is_none();

    let mut cfg = match Config::load_or_default(config_path) {
        Ok(mut c) => {
            if debug_override {
                c.general.debug = true;
            }
            c
        }
        Err(err) => {
            send_ready_status(&mut ready_fd, &format!("ERR:{err}\n"));
            return Err(err);
        }
    };

    // Mask SIGINT, SIGTERM, SIGHUP BEFORE spawning PipeWire's RT thread loop.
    let sfd = match block_and_create_signalfd() {
        Ok(fd) => fd,
        Err(err) => {
            send_ready_status(&mut ready_fd, &format!("ERR:{err}\n"));
            return Err(err);
        }
    };
    let _sfd_guard = FdCloser(sfd);

    let epfd = unsafe { libc::epoll_create1(libc::EPOLL_CLOEXEC) };
    if epfd < 0 {
        let err = format!("epoll_create1 failed: {}", io::Error::last_os_error());
        send_ready_status(&mut ready_fd, &format!("ERR:{err}\n"));
        return Err(err);
    }
    let _epfd_guard = FdCloser(epfd);

    if let Err(err) = epoll_add(epfd, sfd, TOKEN_SIGNAL) {
        send_ready_status(&mut ready_fd, &format!("ERR:{err}\n"));
        return Err(err);
    }

    let udev = match UdevContext::new() {
        Ok(u) => u,
        Err(err) => {
            send_ready_status(&mut ready_fd, &format!("ERR:{err}\n"));
            return Err(err);
        }
    };

    // Enable udev netlink monitor BEFORE initial enumeration to eliminate hotplug race.
    let monitor = match udev.create_monitor() {
        Ok(m) => m,
        Err(err) => {
            send_ready_status(&mut ready_fd, &format!("ERR:{err}\n"));
            return Err(err);
        }
    };
    if let Err(err) = epoll_add(epfd, monitor.fd(), TOKEN_UDEV) {
        send_ready_status(&mut ready_fd, &format!("ERR:{err}\n"));
        return Err(err);
    }

    let mut audio: Option<AudioEngine> = match AudioEngine::new("Dusky Click", &cfg) {
        Ok(engine) => {
            if let Err(err) = epoll_add(epfd, engine.event_fd(), TOKEN_AUDIO) {
                send_ready_status(&mut ready_fd, &format!("ERR:{err}\n"));
                return Err(err);
            }
            Some(engine)
        }
        Err(err) => {
            send_ready_status(&mut ready_fd, &format!("ERR:{err}\n"));
            return Err(err);
        }
    };

    let mut by_fd: HashMap<RawFd, TrackedDevice> = HashMap::new();
    let mut by_path: HashMap<String, RawFd> = HashMap::new();

    let (monitored, eacces_count) =
        rescan_devices(epfd, &udev, &cfg, &mut by_fd, &mut by_path, verbose);
    if monitored == 0 && eacces_count > 0 {
        let err = "Permission denied opening /dev/input/event* devices (ensure user is in the 'input' group)".to_owned();
        send_ready_status(&mut ready_fd, &format!("ERR:{err}\n"));
        return Err(err);
    }

    if verbose {
        let rate = audio
            .as_ref()
            .map_or(cfg.audio.sample_rate, |a| a.negotiated_rate());
        let latency_ms = cfg.audio.buffer_size as f32 / rate.max(1) as f32 * 1000.0;
        println!(
            "[CORE] Dusky Click started | preset={} | rate={}Hz | buffer={} (~{:.1}ms) | devices={}",
            cfg.audio.preset, rate, cfg.audio.buffer_size, latency_ms, monitored
        );
    }

    send_ready_status(&mut ready_fd, "OK\n");

    let mut events = [libc::epoll_event { events: 0, u64: 0 }; 32];
    let mut read_buf = [InputEvent {
        tv_sec: 0,
        tv_usec: 0,
        type_: 0,
        code: 0,
        value: 0,
    }; 64];
    let mut telemetry_buf: Vec<TelemetrySample> = Vec::with_capacity(64);
    let mut last_activity: Option<Instant> = if cfg.audio.idle_suspend_ms > 0 {
        Some(Instant::now())
    } else {
        None
    };
    let mut next_reconnect_at: Option<Instant> = None;
    let mut running = true;

    while running {
        // Attempt PipeWire reconnect if previously disconnected.
        if audio.is_none() {
            let ready_to_try = next_reconnect_at
                .map(|t| Instant::now() >= t)
                .unwrap_or(true);
            if ready_to_try {
                match AudioEngine::new("Dusky Click", &cfg) {
                    Ok(engine) => {
                        let _ = epoll_add(epfd, engine.event_fd(), TOKEN_AUDIO);
                        if verbose {
                            println!("[AUDIO] Reconnected to PipeWire");
                        }
                        audio = Some(engine);
                        next_reconnect_at = None;
                    }
                    Err(err) => {
                        if verbose {
                            eprintln!("[WARN] PipeWire reconnect pending: {err}");
                        }
                        next_reconnect_at = Some(Instant::now() + Duration::from_millis(750));
                    }
                }
            }
        }

        // Compute epoll timeout: -1 when idle/warm (zero wakeups).
        let timeout_ms: c_int = if let Some(retry_at) = next_reconnect_at {
            retry_at
                .saturating_duration_since(Instant::now())
                .as_millis()
                .clamp(50, 1000) as c_int
        } else if cfg.audio.idle_suspend_ms > 0 {
            match (&audio, last_activity) {
                (Some(a), Some(last)) if a.is_active() => {
                    let suspend_after = Duration::from_millis(cfg.audio.idle_suspend_ms as u64);
                    let elapsed = last.elapsed();
                    if elapsed >= suspend_after && a.active_voices() == 0 {
                        0
                    } else if elapsed >= suspend_after {
                        50
                    } else {
                        (suspend_after - elapsed).as_millis().clamp(1, i32::MAX as u128) as c_int
                    }
                }
                _ => -1,
            }
        } else {
            -1
        };

        let nfds = unsafe {
            libc::epoll_wait(
                epfd,
                events.as_mut_ptr(),
                events.len() as c_int,
                timeout_ms,
            )
        };
        if nfds < 0 {
            let err = io::Error::last_os_error();
            if err.kind() == io::ErrorKind::Interrupted {
                continue;
            }
            return Err(format!("epoll_wait failed: {err}"));
        }

        if nfds == 0 {
            if cfg.audio.idle_suspend_ms > 0
                && let (Some(a), Some(last)) = (audio.as_mut(), last_activity)
                && a.is_active()
                && last.elapsed() >= Duration::from_millis(cfg.audio.idle_suspend_ms as u64)
                && a.active_voices() == 0
            {
                let _ = a.set_active(false);
                last_activity = None;
            }
            continue;
        }

        for ev in &events[..nfds as usize] {
            let token = ev.u64;
            match token {
                TOKEN_SIGNAL => {
                    let mut siginfo: libc::signalfd_siginfo = unsafe { std::mem::zeroed() };
                    loop {
                        let n = unsafe {
                            libc::read(
                                sfd,
                                (&mut siginfo as *mut libc::signalfd_siginfo).cast::<c_void>(),
                                std::mem::size_of::<libc::signalfd_siginfo>(),
                            )
                        };
                        if n <= 0 {
                            break;
                        }
                        match siginfo.ssi_signo as c_int {
                            libc::SIGINT | libc::SIGTERM => {
                                running = false;
                            }
                            libc::SIGHUP => {
                                handle_reload(
                                    config_path,
                                    debug_override,
                                    epfd,
                                    &udev,
                                    &mut cfg,
                                    &mut audio,
                                    &mut next_reconnect_at,
                                    &mut last_activity,
                                    &mut by_fd,
                                    &mut by_path,
                                    verbose,
                                );
                            }
                            _ => {}
                        }
                    }
                }

                TOKEN_UDEV => {
                    while let Some((action, node)) = monitor.receive_event() {
                        match action.as_str() {
                            "remove" => {
                                remove_device_by_path(epfd, &mut by_fd, &mut by_path, &node, verbose);
                            }
                            "add" | "change" => {
                                let _ = try_attach_node(
                                    epfd,
                                    &node,
                                    &udev,
                                    &cfg,
                                    &mut by_fd,
                                    &mut by_path,
                                    verbose,
                                );
                            }
                            _ => {}
                        }
                    }
                }

                TOKEN_AUDIO => {
                    let mut lost = false;
                    if let Some(a) = audio.as_ref() {
                        a.drain_event_fd();
                        if a.state().needs_reconnect() {
                            if verbose {
                                let detail = a.last_error();
                                eprintln!("[WARN] PipeWire stream lost ({detail}); reconnecting...");
                            }
                            epoll_del(epfd, a.event_fd());
                            lost = true;
                        }
                    }
                    if lost {
                        audio = None;
                        next_reconnect_at = Some(Instant::now() + Duration::from_millis(300));
                    }
                }

                dev_token if dev_token >= TOKEN_DEV_BASE => {
                    let fd = (dev_token - TOKEN_DEV_BASE) as RawFd;
                    let is_touchpad = match by_fd.get(&fd) {
                        Some(d) => d.is_touchpad,
                        None => continue,
                    };

                    if (ev.events & (libc::EPOLLHUP as u32 | libc::EPOLLERR as u32)) != 0 {
                        remove_device_by_fd(epfd, &mut by_fd, &mut by_path, fd, verbose);
                        continue;
                    }

                    let mut disconnected = false;
                    loop {
                        let n = unsafe {
                            libc::read(
                                fd,
                                read_buf.as_mut_ptr().cast::<c_void>(),
                                std::mem::size_of_val(&read_buf),
                            )
                        };
                        if n < 0 {
                            let err = io::Error::last_os_error();
                            match err.kind() {
                                io::ErrorKind::WouldBlock => break,
                                io::ErrorKind::Interrupted => continue,
                                _ => {
                                    disconnected = true;
                                    break;
                                }
                            }
                        }
                        if n == 0 {
                            disconnected = true;
                            break;
                        }

                        let count = (n as usize) / std::mem::size_of::<InputEvent>();
                        let debug = cfg.general.debug;
                        let release_enabled = cfg.synthesis.enable_key_release;

                        for ie in &read_buf[..count] {
                            if ie.type_ != EV_KEY {
                                continue;
                            }
                            let action = match ie.value {
                                1 => KeyAction::Press,
                                0 if release_enabled => KeyAction::Release,
                                _ => continue, // Ignore key-repeat (value == 2) and disabled releases
                            };
                            if !should_emit_keycode(ie.code, is_touchpad, &cfg) {
                                continue;
                            }
                            if let Some(a) = audio.as_mut() {
                                if !a.is_active() {
                                    let _ = a.set_active(true);
                                }
                                let msg = KeyEventMsg {
                                    code: ie.code,
                                    action,
                                    class: classify_keycode(ie.code),
                                    timestamp_ns: if debug { monotonic_now_ns() } else { 0 },
                                };
                                a.trigger(msg);
                                if cfg.audio.idle_suspend_ms > 0 {
                                    last_activity = Some(Instant::now());
                                }
                            }
                        }
                    }

                    if disconnected {
                        remove_device_by_fd(epfd, &mut by_fd, &mut by_path, fd, verbose);
                    }
                }

                _ => {}
            }
        }

        if verbose
            && cfg.general.debug
            && let Some(a) = audio.as_ref()
        {
            a.drain_telemetry(&mut telemetry_buf);
            for sample in &telemetry_buf {
                let edge = if sample.is_release { "up" } else { "down" };
                println!(
                    "  [debug] {}us [code={} {}]",
                    sample.latency_us, sample.code, edge
                );
            }
        }
    }

    // Explicit ordered teardown before epoll fd closes.
    for (_, dev) in by_fd.drain() {
        epoll_del(epfd, dev.fd);
    }
    by_path.clear();
    if let Some(a) = audio.take() {
        epoll_del(epfd, a.event_fd());
        drop(a);
    }

    if verbose {
        println!("[CORE] Dusky Click stopped.");
    }
    Ok(())
}

#[allow(clippy::too_many_arguments)]
fn handle_reload(
    config_path: &Path,
    debug_override: bool,
    epfd: RawFd,
    udev: &UdevContext,
    cfg: &mut Config,
    audio: &mut Option<AudioEngine>,
    next_reconnect_at: &mut Option<Instant>,
    last_activity: &mut Option<Instant>,
    by_fd: &mut HashMap<RawFd, TrackedDevice>,
    by_path: &mut HashMap<String, RawFd>,
    verbose: bool,
) {
    let mut new_cfg = match Config::load_or_default(config_path) {
        Ok(c) => c,
        Err(err) => {
            if verbose {
                eprintln!("[WARN] Config reload skipped: {err}");
            }
            return;
        }
    };
    if debug_override {
        new_cfg.general.debug = true;
    }

    let format_changed = cfg.stream_format_changed(&new_cfg);
    let filters_changed = cfg.device_filters_changed(&new_cfg);
    *cfg = new_cfg;

    if format_changed {
        if let Some(old) = audio.take() {
            epoll_del(epfd, old.event_fd());
            drop(old);
        }
        match AudioEngine::new("Dusky Click", cfg) {
            Ok(engine) => {
                let _ = epoll_add(epfd, engine.event_fd(), TOKEN_AUDIO);
                *audio = Some(engine);
                *next_reconnect_at = None;
            }
            Err(err) => {
                if verbose {
                    eprintln!("[WARN] Audio stream recreation failed on reload: {err}");
                }
                *next_reconnect_at = Some(Instant::now() + Duration::from_millis(500));
            }
        }
    } else if let Some(a) = audio.as_mut() {
        a.update_params(cfg.to_dsp_params(), cfg.general.debug);
        if cfg.audio.idle_suspend_ms == 0 && !a.is_active() {
            let _ = a.set_active(true);
        }
    }

    if cfg.audio.idle_suspend_ms > 0 && last_activity.is_none() {
        *last_activity = Some(Instant::now());
    } else if cfg.audio.idle_suspend_ms == 0 {
        *last_activity = None;
    }

    if filters_changed {
        let _ = rescan_devices(epfd, udev, cfg, by_fd, by_path, verbose);
    }

    if verbose {
        println!(
            "[CORE] Reloaded config | preset={} | vol={:.2} | release={} | mouse={}",
            cfg.audio.preset,
            cfg.audio.volume,
            cfg.synthesis.enable_key_release,
            cfg.devices.enable_mouse_sounds
        );
    }
}

pub fn current_username() -> String {
    let uid = unsafe { libc::getuid() };
    let pw = unsafe { libc::getpwuid(uid) };
    if !pw.is_null() {
        let name_ptr = unsafe { (*pw).pw_name };
        if !name_ptr.is_null() {
            return unsafe { CStr::from_ptr(name_ptr) }
                .to_string_lossy()
                .into_owned();
        }
    }
    PathBuf::from(std::env::var("USER").unwrap_or_else(|_| "user".to_owned()))
        .to_string_lossy()
        .into_owned()
}
