use std::collections::{HashMap, HashSet};
use std::env;
use std::ffi::{CStr, CString, c_char, c_int, c_void};
use std::io;
use std::os::fd::RawFd;
use std::os::unix::ffi::OsStrExt;
use std::path::Path;
use std::time::{Duration, Instant};

use crate::audio::{
    AudioEngine, PackLoadStatus, TelemetrySample, ensure_pipewire_available, monotonic_now_ns,
};
use crate::config::{Config, xdg_runtime_dir};
use crate::dsp::{KeyAction, KeyEventMsg, classify_keycode};

const EV_KEY: u16 = 0x01;
const EV_REL: u16 = 0x02;
const EV_ABS: u16 = 0x03;

const REL_X: usize = 0x00;
const REL_Y: usize = 0x01;
const ABS_MT_POSITION_X: usize = 0x35;
const INPUT_PROP_DIRECT: usize = 0x01;

const BTN_MISC_START: usize = 0x100;
const BTN_MISC_END: usize = 0x10f;
const BTN_LEFT: usize = 0x110;
const BTN_MOUSE_END: usize = 0x11f;
const BTN_JOYSTICK: usize = 0x120;
const BTN_GAMEPAD_END: usize = 0x13f;
const BTN_TOOL_PEN: usize = 0x140;
const BTN_TOOL_AIRBRUSH: usize = 0x144;
const BTN_TOOL_FINGER: usize = 0x145;
const BTN_STYLUS: usize = 0x14b;
const BTN_WHEEL_END: usize = 0x15f;

const EV_MAX: usize = 0x1f;
const KEY_MAX: usize = 0x2ff;
const REL_MAX: usize = 0x0f;
const ABS_MAX: usize = 0x3f;
const PROP_MAX: usize = 0x1f;

const TOKEN_SIGNAL: u64 = 1;
const TOKEN_UDEV: u64 = 2;
const TOKEN_AUDIO: u64 = 3;
const TOKEN_HYPRLAND: u64 = 4;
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

const fn ioc_read(ty: u8, nr: u8, size: usize) -> libc::Ioctl {
    (2 as libc::Ioctl) << 30
        | ((size as libc::Ioctl) << 16)
        | ((ty as libc::Ioctl) << 8)
        | (nr as libc::Ioctl)
}

const fn ioc_write(ty: u8, nr: u8, size: usize) -> libc::Ioctl {
    (1 as libc::Ioctl) << 30
        | ((size as libc::Ioctl) << 16)
        | ((ty as libc::Ioctl) << 8)
        | (nr as libc::Ioctl)
}

const EVIOCSCLOCKID: libc::Ioctl = ioc_write(b'E', 0xa0, std::mem::size_of::<c_int>());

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
    IgnoredNonTyping,
    IgnoredTouchscreen,
    IgnoredTablet,
    IgnoredGamepad,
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
    pub is_touchscreen: bool,
    pub is_tablet: bool,
    pub is_keyboard: bool,
    pub is_mouse: bool,
    pub is_gamepad: bool,
    pub has_typing_keys: bool,
    pub has_any_key: bool,
    pub has_btn_left: bool,
    pub has_ev_abs: bool,
    pub outcome: FilterOutcome,
}

pub struct InspectReport {
    pub devices: Vec<InspectedDevice>,
    pub permission_denied: usize,
}

#[derive(Default)]
struct UdevInputTags {
    touchpad: Option<bool>,
    is_touchscreen: bool,
    is_tablet: bool,
    is_joystick: bool,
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

    fn query_udev_tags(&self, rdev: libc::dev_t) -> UdevInputTags {
        let mut tags = UdevInputTags::default();
        let dev = unsafe { udev_device_new_from_devnum(self.raw, b'c' as c_char, rdev) };
        if dev.is_null() {
            return tags;
        }
        unsafe {
            let prop_is_one = |key: &CStr| -> bool {
                let val = udev_device_get_property_value(dev, key.as_ptr());
                !val.is_null() && CStr::from_ptr(val).to_bytes() == b"1"
            };
            let tp = prop_is_one(c"ID_INPUT_TOUCHPAD");
            let ts = prop_is_one(c"ID_INPUT_TOUCHSCREEN");
            tags.is_touchscreen = ts;
            tags.is_tablet = prop_is_one(c"ID_INPUT_TABLET");
            tags.is_joystick = prop_is_one(c"ID_INPUT_JOYSTICK");
            tags.touchpad = if tp {
                Some(true)
            } else if ts {
                Some(false)
            } else {
                None
            };
            udev_device_unref(dev);
        }
        tags
    }

    fn enumerate_event_nodes(&self) -> Vec<String> {
        let mut nodes = Vec::new();
        let en = unsafe { udev_enumerate_new(self.raw) };
        if en.is_null() {
            return nodes;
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

fn set_evdev_monotonic_clock(fd: RawFd) -> bool {
    let mut clk: c_int = libc::CLOCK_MONOTONIC;
    unsafe { libc::ioctl(fd, EVIOCSCLOCKID, &mut clk) == 0 }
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
    let mut prop_bits = [0u8; (PROP_MAX / 8) + 1];

    unsafe {
        let _ = libc::ioctl(
            fd,
            ioc_read(b'E', 0x20, ev_bits.len()),
            ev_bits.as_mut_ptr(),
        );
        let _ = libc::ioctl(
            fd,
            ioc_read(b'E', 0x09, prop_bits.len()),
            prop_bits.as_mut_ptr(),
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

    let tags = udev.query_udev_tags(st.st_rdev);

    let (is_touchpad, touchpad_source) = match tags.touchpad {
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

    let is_tablet = tags.is_tablet
        || (has_ev_key
            && ((BTN_TOOL_PEN..=BTN_TOOL_AIRBRUSH).any(|c| test_bit(&key_bits, c))
                || test_bit(&key_bits, BTN_STYLUS)));

    let is_touchscreen = tags.is_touchscreen
        || (!is_touchpad
            && !is_tablet
            && has_ev_abs
            && test_bit(&prop_bits, INPUT_PROP_DIRECT));

    let is_gamepad = tags.is_joystick
        || (has_ev_key && (BTN_JOYSTICK..=BTN_GAMEPAD_END).any(|c| test_bit(&key_bits, c)));

    let mut std_kb_keys = 0usize;
    let mut has_typing_keys = false;
    if has_ev_key {
        for code in 1..=83usize {
            if test_bit(&key_bits, code) {
                std_kb_keys += 1;
                has_typing_keys = true;
            }
        }
        if test_bit(&key_bits, 87) {
            std_kb_keys += 1;
            has_typing_keys = true;
        }
        if test_bit(&key_bits, 88) {
            std_kb_keys += 1;
            has_typing_keys = true;
        }
        if !has_typing_keys {
            has_typing_keys = (84..=111usize).any(|c| test_bit(&key_bits, c))
                || (125..=127usize).any(|c| test_bit(&key_bits, c))
                || (183..=194usize).any(|c| test_bit(&key_bits, c));
        }
    }

    let is_keyboard = std_kb_keys >= 20;
    let is_mouse =
        has_ev_rel && test_bit(&rel_bits, REL_X) && test_bit(&rel_bits, REL_Y) && !is_touchpad;
    let has_btn_left = has_ev_key && test_bit(&key_bits, BTN_LEFT);
    let has_mouse_buttons =
        has_ev_key && (BTN_LEFT..=BTN_MOUSE_END).any(|c| test_bit(&key_bits, c));
    let has_any_key = has_ev_key && key_bits.iter().any(|&b| b != 0);

    let outcome = evaluate_filter(
        &name,
        has_ev_key,
        is_touchpad,
        touchpad_source,
        is_touchscreen,
        is_tablet,
        is_gamepad,
        is_keyboard,
        has_typing_keys,
        is_mouse,
        has_mouse_buttons,
        cfg,
    );

    Ok(InspectedDevice {
        path: path.to_owned(),
        name,
        inode: st.st_ino,
        is_touchpad,
        is_touchscreen,
        is_tablet,
        is_keyboard,
        is_mouse,
        is_gamepad,
        has_typing_keys,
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
    is_touchscreen: bool,
    is_tablet: bool,
    is_gamepad: bool,
    is_keyboard: bool,
    has_typing_keys: bool,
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

    if !is_keyboard {
        if is_touchscreen {
            return FilterOutcome::IgnoredTouchscreen;
        }
        if is_tablet {
            return FilterOutcome::IgnoredTablet;
        }
        if is_gamepad {
            return FilterOutcome::IgnoredGamepad;
        }
    }

    let allow_touchpad = is_touchpad && cfg.devices.enable_trackpad_sounds;
    let is_mouse_like = is_mouse || has_mouse_buttons;

    if !cfg.devices.enable_mouse_sounds && !is_keyboard && !allow_touchpad && is_mouse_like {
        return FilterOutcome::FilteredMouse;
    }

    if !is_keyboard
        && !has_typing_keys
        && !allow_touchpad
        && !(cfg.devices.enable_mouse_sounds && is_mouse_like)
    {
        return FilterOutcome::IgnoredNonTyping;
    }

    FilterOutcome::Monitored
}

#[inline]
pub fn should_emit_keycode(code: u16, is_touchpad: bool, cfg: &Config) -> bool {
    let c = code as usize;
    // Unconditionally suppress misc/joystick/gamepad/digitizer/touch/stylus/wheel/dpad codes.
    if (BTN_MISC_START..=BTN_MISC_END).contains(&c)
        || (BTN_JOYSTICK..=BTN_WHEEL_END).contains(&c)
        || (0x220..=0x223).contains(&c)
        || (0x2c0..=0x2e7).contains(&c)
    {
        return false;
    }
    // Mouse buttons (BTN_LEFT..=0x11f, including extended multi-button gaming mouse buttons)
    if (BTN_LEFT..=BTN_MOUSE_END).contains(&c) {
        return cfg.devices.enable_mouse_sounds
            || (is_touchpad && cfg.devices.enable_trackpad_sounds);
    }
    c > 0 && c <= KEY_MAX
}

pub fn inspect_all_devices(cfg: &Config) -> Result<InspectReport, String> {
    let udev = UdevContext::new()?;
    let nodes = udev.enumerate_event_nodes();
    let mut devices = Vec::with_capacity(nodes.len());
    let mut permission_denied = 0usize;

    for path in nodes {
        let fd = match open_evdev_readonly(&path) {
            Ok(fd) => fd,
            Err(err) => {
                if err.kind() == io::ErrorKind::PermissionDenied {
                    permission_denied += 1;
                }
                continue;
            }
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

    Ok(InspectReport {
        devices,
        permission_denied,
    })
}

struct TrackedDevice {
    fd: RawFd,
    path: String,
    name: String,
    inode: u64,
    is_touchpad: bool,
    monotonic_clock: bool,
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

fn epoll_add_events(epfd: RawFd, fd: RawFd, token: u64, events: u32) -> Result<(), String> {
    let mut ev = libc::epoll_event { events, u64: token };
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

fn epoll_add(epfd: RawFd, fd: RawFd, token: u64) -> Result<(), String> {
    epoll_add_events(epfd, fd, token, libc::EPOLLIN as u32)
}

fn epoll_del(epfd: RawFd, fd: RawFd) {
    if fd >= 0 {
        unsafe {
            libc::epoll_ctl(epfd, libc::EPOLL_CTL_DEL, fd, std::ptr::null_mut());
        }
    }
}

fn connect_hyprland_event_socket() -> Option<RawFd> {
    let sig = env::var("HYPRLAND_INSTANCE_SIGNATURE")
        .ok()
        .filter(|s| !s.trim().is_empty())?;
    let sock_path = xdg_runtime_dir()
        .join("hypr")
        .join(sig)
        .join(".socket2.sock");
    let path_bytes = sock_path.as_os_str().as_bytes();

    let mut addr: libc::sockaddr_un = unsafe { std::mem::zeroed() };
    if path_bytes.len() >= addr.sun_path.len() {
        return None;
    }
    addr.sun_family = libc::AF_UNIX as libc::sa_family_t;
    for (dst, &src) in addr.sun_path.iter_mut().zip(path_bytes.iter()) {
        *dst = src as c_char;
    }

    let fd = unsafe {
        libc::socket(
            libc::AF_UNIX,
            libc::SOCK_STREAM | libc::SOCK_NONBLOCK | libc::SOCK_CLOEXEC,
            0,
        )
    };
    if fd < 0 {
        return None;
    }

    let addr_len = (std::mem::offset_of!(libc::sockaddr_un, sun_path) + path_bytes.len() + 1)
        as libc::socklen_t;
    let rc = unsafe {
        libc::connect(
            fd,
            (&addr as *const libc::sockaddr_un).cast::<libc::sockaddr>(),
            addr_len,
        )
    };
    if rc != 0 {
        unsafe {
            libc::close(fd);
        }
        return None;
    }

    let _ = unsafe { libc::shutdown(fd, libc::SHUT_WR) };
    Some(fd)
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

pub fn send_ready_status(ready_fd: &mut Option<RawFd>, msg: &str) {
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

fn remove_device_by_token(
    epfd: RawFd,
    by_token: &mut HashMap<u64, TrackedDevice>,
    by_path: &mut HashMap<String, u64>,
    token: u64,
    verbose: bool,
) {
    if let Some(dev) = by_token.remove(&token) {
        epoll_del(epfd, dev.fd);
        if by_path.get(&dev.path).copied() == Some(token) {
            by_path.remove(&dev.path);
        }
        if verbose {
            println!("[-] Disconnected: {} ({})", dev.name, dev.path);
        }
    }
}

fn remove_device_by_path(
    epfd: RawFd,
    by_token: &mut HashMap<u64, TrackedDevice>,
    by_path: &mut HashMap<String, u64>,
    path: &str,
    verbose: bool,
) {
    if let Some(token) = by_path.remove(path) {
        remove_device_by_token(epfd, by_token, by_path, token, verbose);
    }
}

#[allow(clippy::too_many_arguments)]
fn try_attach_node(
    epfd: RawFd,
    path: &str,
    udev: &UdevContext,
    cfg: &Config,
    next_token: &mut u64,
    by_token: &mut HashMap<u64, TrackedDevice>,
    by_path: &mut HashMap<String, u64>,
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

    if let Some(&existing_token) = by_path.get(path) {
        if let Some(existing) = by_token.get(&existing_token)
            && existing.inode == info.inode
        {
            unsafe {
                libc::close(fd);
            }
            if !matches!(info.outcome, FilterOutcome::Monitored) {
                remove_device_by_path(epfd, by_token, by_path, path, verbose);
            }
            return Ok(false);
        }
        remove_device_by_path(epfd, by_token, by_path, path, verbose);
    }

    match &info.outcome {
        FilterOutcome::Monitored => {
            let monotonic_clock = set_evdev_monotonic_clock(fd);
            let token = *next_token;
            *next_token = next_token.wrapping_add(1).max(TOKEN_DEV_BASE);
            if let Err(err) = epoll_add(epfd, fd, token) {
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
            by_path.insert(info.path.clone(), token);
            by_token.insert(
                token,
                TrackedDevice {
                    fd,
                    path: info.path,
                    name: info.name,
                    inode: info.inode,
                    is_touchpad: info.is_touchpad,
                    monotonic_clock,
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
        FilterOutcome::IgnoredNoEvKey
        | FilterOutcome::IgnoredNonTyping
        | FilterOutcome::IgnoredTouchscreen
        | FilterOutcome::IgnoredTablet
        | FilterOutcome::IgnoredGamepad => {
            unsafe {
                libc::close(fd);
            }
            Ok(false)
        }
    }
}

#[allow(clippy::too_many_arguments)]
fn rescan_devices(
    epfd: RawFd,
    udev: &UdevContext,
    cfg: &Config,
    next_token: &mut u64,
    by_token: &mut HashMap<u64, TrackedDevice>,
    by_path: &mut HashMap<String, u64>,
    verbose: bool,
) -> (usize, usize) {
    let nodes = udev.enumerate_event_nodes();
    let mut eacces_count = 0usize;
    let mut kept_paths: HashSet<String> = HashSet::with_capacity(by_path.len());

    // Re-evaluate already tracked devices first so newly excluded ones detach cleanly,
    // without re-opening and double-probing nodes that remain valid.
    let existing_paths: Vec<String> = by_path.keys().cloned().collect();
    for path in existing_paths {
        if let Some(&token) = by_path.get(&path)
            && let Some(dev) = by_token.get(&token)
        {
            match probe_open_fd(dev.fd, &path, udev, cfg) {
                Ok(info) if matches!(info.outcome, FilterOutcome::Monitored) => {
                    if let Some(dev_mut) = by_token.get_mut(&token) {
                        dev_mut.is_touchpad = info.is_touchpad;
                    }
                    kept_paths.insert(path);
                }
                _ => {
                    remove_device_by_path(epfd, by_token, by_path, &path, verbose);
                }
            }
        }
    }

    for path in &nodes {
        if kept_paths.contains(path) {
            continue;
        }
        if let Err(io::ErrorKind::PermissionDenied) =
            try_attach_node(epfd, path, udev, cfg, next_token, by_token, by_path, verbose)
        {
            eacces_count += 1;
        }
    }

    (by_token.len(), if nodes.is_empty() { 0 } else { eacces_count })
}

#[inline]
fn min_timeout(current: Option<c_int>, candidate: c_int) -> Option<c_int> {
    Some(match current {
        Some(cur) => cur.min(candidate),
        None => candidate,
    })
}

fn log_pack_warnings(status: &PackLoadStatus, cfg: &Config, verbose: bool) {
    if !verbose {
        return;
    }
    match status {
        PackLoadStatus::Loaded {
            pack_name,
            skipped_clips,
            ..
        } if *skipped_clips > 0 => {
            eprintln!(
                "[WARN] Skipped {skipped_clips} unreadable/invalid clip(s) while loading soundpack '{pack_name}'."
            );
        }
        PackLoadStatus::FallbackToProcedural { pack_name, reason } => {
            eprintln!(
                "[WARN] Soundpack '{pack_name}' unavailable ({reason}); falling back to procedural preset '{}'.",
                cfg.audio.preset
            );
        }
        _ => {}
    }
}

fn format_active_engine_tag(status: &PackLoadStatus, cfg: &Config) -> String {
    match status {
        PackLoadStatus::Loaded {
            pack_name,
            unique_clips,
            mapped_keys,
            ram_bytes,
            ..
        } => {
            let kb = (*ram_bytes as f64) / 1024.0;
            format!(
                "mode=soundpack | pack={pack_name} ({unique_clips} clips, {mapped_keys} keys, {kb:.0}KB)"
            )
        }
        PackLoadStatus::FallbackToProcedural { .. } => {
            format!("mode=procedural (fallback) | preset={}", cfg.audio.preset)
        }
        PackLoadStatus::ProceduralMode => {
            format!("mode=procedural | preset={}", cfg.audio.preset)
        }
    }
}

pub fn run_daemon(
    config_path: &Path,
    mut cfg: Config,
    debug_override: bool,
    mut ready_fd: Option<RawFd>,
    ready_confirmed: &mut bool,
) -> Result<(), String> {
    let verbose = ready_fd.is_none();
    if debug_override {
        cfg.general.debug = true;
    }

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

    // Couple daemon lifetime to the active Hyprland session when running under Hyprland.
    let hypr_fd = connect_hyprland_event_socket();
    let _hypr_guard = hypr_fd.map(FdCloser);
    if let Some(hfd) = hypr_fd {
        let _ = epoll_add_events(
            epfd,
            hfd,
            TOKEN_HYPRLAND,
            (libc::EPOLLIN | libc::EPOLLRDHUP) as u32,
        );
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

    // One-time non-blocking PipeWire service startup hint; reconnect loop never calls systemctl.
    ensure_pipewire_available();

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

    let mut next_token: u64 = TOKEN_DEV_BASE;
    let mut by_token: HashMap<u64, TrackedDevice> = HashMap::new();
    let mut by_path: HashMap<String, u64> = HashMap::new();
    let mut pending_attach_retries: HashMap<String, Instant> = HashMap::new();

    let (monitored, eacces_count) = rescan_devices(
        epfd,
        &udev,
        &cfg,
        &mut next_token,
        &mut by_token,
        &mut by_path,
        verbose,
    );
    if monitored == 0 && eacces_count > 0 {
        let err = "Permission denied opening /dev/input/event* devices (ensure user is in the 'input' group)".to_owned();
        send_ready_status(&mut ready_fd, &format!("ERR:{err}\n"));
        return Err(err);
    }

    if verbose && let Some(a) = audio.as_ref() {
        log_pack_warnings(a.pack_status(), &cfg, verbose);
        let rate = a.negotiated_rate();
        let latency_ms = cfg.audio.buffer_size as f32 / rate.max(1) as f32 * 1000.0;
        let engine_tag = format_active_engine_tag(a.pack_status(), &cfg);
        println!(
            "[CORE] Dusky Click started | {engine_tag} | rate={rate}Hz | buffer={} (~{latency_ms:.1}ms) | devices={monitored}",
            cfg.audio.buffer_size
        );
    }

    send_ready_status(&mut ready_fd, "OK\n");
    *ready_confirmed = true;

    let mut events = [libc::epoll_event { events: 0, u64: 0 }; 32];
    let mut read_buf: [libc::input_event; 64] = unsafe { std::mem::zeroed() };
    let mut hypr_discard = [0u8; 512];
    let mut telemetry_buf: Vec<TelemetrySample> = Vec::with_capacity(64);
    let mut last_activity: Option<Instant> = if cfg.audio.idle_suspend_ms > 0 {
        Some(Instant::now())
    } else {
        None
    };
    let mut next_reconnect_at: Option<Instant> = None;
    let mut debug_flush_until: Option<Instant> = None;
    let mut running = true;

    while running {
        let now = Instant::now();

        // Process any single delayed hotplug permission retries (e.g. logind ACL settle).
        if !pending_attach_retries.is_empty() {
            let due: Vec<String> = pending_attach_retries
                .iter()
                .filter_map(|(path, &at)| if now >= at { Some(path.clone()) } else { None })
                .collect();
            for path in due {
                pending_attach_retries.remove(&path);
                let _ = try_attach_node(
                    epfd,
                    &path,
                    &udev,
                    &cfg,
                    &mut next_token,
                    &mut by_token,
                    &mut by_path,
                    verbose,
                );
            }
        }

        // Attempt PipeWire reconnect if previously disconnected (non-blocking, no systemctl).
        if audio.is_none() {
            let ready_to_try = next_reconnect_at.is_none_or(|t| now >= t);
            if ready_to_try {
                match AudioEngine::new("Dusky Click", &cfg) {
                    Ok(engine) => {
                        let _ = epoll_add(epfd, engine.event_fd(), TOKEN_AUDIO);
                        if verbose {
                            log_pack_warnings(engine.pack_status(), &cfg, verbose);
                            println!(
                                "[AUDIO] Reconnected to PipeWire ({}Hz, {})",
                                engine.negotiated_rate(),
                                format_active_engine_tag(engine.pack_status(), &cfg)
                            );
                        }
                        audio = Some(engine);
                        next_reconnect_at = None;
                        if cfg.audio.idle_suspend_ms > 0 {
                            last_activity = Some(Instant::now());
                        }
                    }
                    Err(err) => {
                        if verbose {
                            eprintln!("[WARN] PipeWire reconnect pending: {err}");
                        }
                        next_reconnect_at = Some(now + Duration::from_millis(750));
                    }
                }
            }
        }

        // Suspend idle stream directly before epoll_wait so we sleep at -1 with zero extra wakeups.
        if cfg.audio.idle_suspend_ms > 0
            && let (Some(a), Some(last)) = (audio.as_mut(), last_activity)
            && a.is_active()
            && last.elapsed() >= Duration::from_millis(cfg.audio.idle_suspend_ms as u64)
            && a.active_voices() == 0
        {
            if a.set_active(false).is_err() && a.state().needs_reconnect() {
                epoll_del(epfd, a.event_fd());
                audio = None;
                next_reconnect_at = Some(Instant::now() + Duration::from_millis(300));
            }
            last_activity = None;
        }

        // Compute minimal epoll timeout: -1 (infinite sleep, zero wakeups) whenever idle/warm.
        let mut timeout_opt: Option<c_int> = None;

        if let Some(retry_at) = next_reconnect_at {
            let ms = retry_at
                .saturating_duration_since(now)
                .as_millis()
                .clamp(50, 1000) as c_int;
            timeout_opt = min_timeout(timeout_opt, ms);
        }

        if let Some(&earliest_retry) = pending_attach_retries.values().min() {
            let ms = earliest_retry
                .saturating_duration_since(now)
                .as_millis()
                .clamp(10, 500) as c_int;
            timeout_opt = min_timeout(timeout_opt, ms);
        }

        if cfg.audio.idle_suspend_ms > 0
            && let (Some(a), Some(last)) = (audio.as_ref(), last_activity)
            && a.is_active()
        {
            let suspend_after = Duration::from_millis(cfg.audio.idle_suspend_ms as u64);
            let elapsed = last.elapsed();
            let ms = if elapsed >= suspend_after {
                50
            } else {
                (suspend_after - elapsed)
                    .as_millis()
                    .clamp(1, i32::MAX as u128) as c_int
            };
            timeout_opt = min_timeout(timeout_opt, ms);
        }

        if verbose
            && cfg.general.debug
            && let Some(until) = debug_flush_until
        {
            if now < until {
                timeout_opt = min_timeout(timeout_opt, 10);
            } else {
                debug_flush_until = None;
            }
        }

        let timeout_ms = timeout_opt.unwrap_or(-1);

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
                                    &mut next_token,
                                    &mut by_token,
                                    &mut by_path,
                                    verbose,
                                );
                            }
                            _ => {}
                        }
                    }
                }

                TOKEN_HYPRLAND => {
                    if let Some(hfd) = hypr_fd {
                        let mut session_ended = false;
                        loop {
                            let n = unsafe {
                                libc::read(
                                    hfd,
                                    hypr_discard.as_mut_ptr().cast::<c_void>(),
                                    hypr_discard.len(),
                                )
                            };
                            if n > 0 {
                                continue;
                            }
                            if n == 0 {
                                session_ended = true;
                                break;
                            }
                            let err = io::Error::last_os_error();
                            match err.kind() {
                                io::ErrorKind::WouldBlock => break,
                                io::ErrorKind::Interrupted => continue,
                                _ => {
                                    session_ended = true;
                                    break;
                                }
                            }
                        }
                        if session_ended
                            || (ev.events
                                & (libc::EPOLLHUP as u32
                                    | libc::EPOLLERR as u32
                                    | libc::EPOLLRDHUP as u32))
                                != 0
                        {
                            if verbose {
                                println!("[CORE] Hyprland session ended; shutting down.");
                            }
                            running = false;
                        }
                    }
                }

                TOKEN_UDEV => {
                    while let Some((action, node)) = monitor.receive_event() {
                        match action.as_str() {
                            "remove" => {
                                pending_attach_retries.remove(&node);
                                remove_device_by_path(
                                    epfd,
                                    &mut by_token,
                                    &mut by_path,
                                    &node,
                                    verbose,
                                );
                            }
                            "add" | "change" => match try_attach_node(
                                epfd,
                                &node,
                                &udev,
                                &cfg,
                                &mut next_token,
                                &mut by_token,
                                &mut by_path,
                                verbose,
                            ) {
                                Err(io::ErrorKind::PermissionDenied) => {
                                    pending_attach_retries
                                        .entry(node)
                                        .or_insert_with(|| Instant::now() + Duration::from_millis(250));
                                }
                                _ => {
                                    pending_attach_retries.remove(&node);
                                }
                            },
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
                    let (fd, is_touchpad, monotonic_clock) = match by_token.get(&dev_token) {
                        Some(d) => (d.fd, d.is_touchpad, d.monotonic_clock),
                        None => continue,
                    };

                    if (ev.events & (libc::EPOLLHUP as u32 | libc::EPOLLERR as u32)) != 0 {
                        remove_device_by_token(epfd, &mut by_token, &mut by_path, dev_token, verbose);
                        continue;
                    }

                    let soundpack_active = audio.as_ref().is_some_and(|a| a.is_soundpack_active());
                    let release_enabled = !soundpack_active && cfg.synthesis.enable_key_release;
                    let debug = cfg.general.debug;

                    let mut disconnected = false;
                    let mut audio_lost = false;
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

                        let count = (n as usize) / std::mem::size_of::<libc::input_event>();

                        for ie in &read_buf[..count] {
                            if ie.type_ != EV_KEY {
                                continue;
                            }
                            let action = match ie.value {
                                1 => KeyAction::Press,
                                0 if release_enabled => KeyAction::Release,
                                _ => continue, // Ignore key-repeat (value == 2), soundpack releases, and disabled releases
                            };
                            if !should_emit_keycode(ie.code, is_touchpad, &cfg) {
                                continue;
                            }
                            if !audio_lost && let Some(a) = audio.as_mut() {
                                if !a.is_active()
                                    && a.set_active(true).is_err()
                                    && a.state().needs_reconnect()
                                {
                                    epoll_del(epfd, a.event_fd());
                                    audio_lost = true;
                                    continue;
                                }
                                let timestamp_ns = if debug {
                                    if monotonic_clock
                                        && ie.time.tv_sec >= 0
                                        && ie.time.tv_usec >= 0
                                    {
                                        let ns = (ie.time.tv_sec as u64)
                                            .saturating_mul(1_000_000_000)
                                            .saturating_add(
                                                (ie.time.tv_usec as u64).saturating_mul(1_000),
                                            );
                                        if ns > 0 { ns } else { monotonic_now_ns() }
                                    } else {
                                        monotonic_now_ns()
                                    }
                                } else {
                                    0
                                };
                                let msg = KeyEventMsg {
                                    code: ie.code,
                                    action,
                                    class: classify_keycode(ie.code),
                                    timestamp_ns,
                                };
                                a.trigger(msg);
                                if verbose && debug {
                                    debug_flush_until =
                                        Some(Instant::now() + Duration::from_millis(60));
                                }
                                if cfg.audio.idle_suspend_ms > 0 {
                                    last_activity = Some(Instant::now());
                                }
                            }
                        }
                    }

                    if audio_lost {
                        audio = None;
                        next_reconnect_at = Some(Instant::now() + Duration::from_millis(300));
                    }

                    if disconnected {
                        remove_device_by_token(epfd, &mut by_token, &mut by_path, dev_token, verbose);
                    }
                }

                _ => {}
            }
        }

        // Reclaim any sample banks retired by the RT thread after all evdev batches are dispatched.
        if let Some(a) = audio.as_ref() {
            a.reclaim_retired();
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
    for (_, dev) in by_token.drain() {
        epoll_del(epfd, dev.fd);
    }
    by_path.clear();
    if let Some(hfd) = hypr_fd {
        epoll_del(epfd, hfd);
    }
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
    next_token: &mut u64,
    by_token: &mut HashMap<u64, TrackedDevice>,
    by_path: &mut HashMap<String, u64>,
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
                if verbose {
                    log_pack_warnings(engine.pack_status(), cfg, verbose);
                }
                *audio = Some(engine);
                *next_reconnect_at = None;
                if cfg.audio.idle_suspend_ms > 0 {
                    *last_activity = Some(Instant::now());
                }
            }
            Err(err) => {
                if verbose {
                    eprintln!("[WARN] Audio stream recreation failed on reload: {err}");
                }
                *next_reconnect_at = Some(Instant::now() + Duration::from_millis(500));
            }
        }
    } else if let Some(a) = audio.as_mut() {
        // Signature-gated check: skips disk decoding on pure DSP slider edits (volume, stereo, etc.)
        // while still reloading immediately if mode, pack, config.json, or clip files changed.
        let bank_changed = a.apply_config(cfg, true);
        if bank_changed && verbose {
            log_pack_warnings(a.pack_status(), cfg, verbose);
        }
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
        let _ = rescan_devices(epfd, udev, cfg, next_token, by_token, by_path, verbose);
    }

    if verbose {
        let engine_tag = match audio.as_ref() {
            Some(a) => format_active_engine_tag(a.pack_status(), cfg),
            None => format!("mode={} | preset={}", cfg.audio.mode, cfg.audio.preset),
        };
        println!(
            "[CORE] Reloaded config | {engine_tag} | vol={:.2} | release={} | mouse={}",
            cfg.audio.volume, cfg.synthesis.enable_key_release, cfg.devices.enable_mouse_sounds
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
    env::var("USER").unwrap_or_else(|_| "user".to_owned())
}
