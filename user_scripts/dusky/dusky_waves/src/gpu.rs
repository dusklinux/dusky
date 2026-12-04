//! Zero-wakeup primary GPU discovery and Vulkan/EGL driver pinning.
//!
//! Runs strictly on the main thread after connecting to Wayland (for optional
//! `zwp_linux_dmabuf_v1` `main_device` discovery) and strictly before any GPU
//! library loads or child processes spawn. Explicit user GPU/offload/layer
//! environment variables always take precedence.

use std::env;
use std::fs;
use std::path::Path;
use std::process::Command;
use std::sync::OnceLock;

const VENDOR_INTEL: u32 = 0x8086;
const VENDOR_AMD: u32 = 0x1002;
const VENDOR_NVIDIA: u32 = 0x10de;
const VENDOR_VIRTIO: u32 = 0x1af4;

const FALLBACK_DRIVERS: &[&str] = &[
    "simpledrm",
    "vesadrm",
    "ofdrm",
    "efifb",
    "simple-framebuffer",
];
const BMC_DRIVERS: &[&str] = &["ast", "mgag200"];

const MESA_EGL_VENDOR_JSON: &str = "/usr/share/glvnd/egl_vendor.d/50_mesa.json";
const NVIDIA_EGL_VENDOR_JSON: &str = "/usr/share/glvnd/egl_vendor.d/10_nvidia.json";

/// Discovered primary compositor GPU identity used for driver pinning and adapter matching.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct PrimaryGpu {
    pub vendor_id: u32,
    pub device_id: u32,
    pub driver: String,
    pub pci_bdf: String,
    pub is_discrete_primary: bool,
}

static AUTOMATIC_ENV: OnceLock<Vec<&'static str>> = OnceLock::new();
static PRIMARY_GPU: OnceLock<Option<PrimaryGpu>> = OnceLock::new();

#[derive(Debug, Clone)]
struct SysfsDeviceInfo {
    vendor_id: u32,
    device_id: u32,
    driver: String,
    pci_bdf: String,
    boot_vga: u8,
    runtime_status: String,
}

/// Pins compositor GPU drivers strictly on the main thread before graphics or child init.
///
/// `dmabuf_main_device` is the optional `dev_t` reported by the Wayland compositor via
/// `zwp_linux_dmabuf_v1` default feedback.
pub fn optimize_environment(dmabuf_main_device: Option<libc::dev_t>) {
    AUTOMATIC_ENV.get_or_init(|| configure_environment(dmabuf_main_device));
}

/// Returns the discovered primary GPU, if resolved and not overridden by explicit user env vars.
pub fn primary_gpu() -> Option<&'static PrimaryGpu> {
    PRIMARY_GPU.get().and_then(Option::as_ref)
}

/// Strips automatic GPU tuning variables from spawned child processes (`cava`, `notify-send`).
pub fn inherit_session_environment(command: &mut Command) {
    if let Some(keys) = AUTOMATIC_ENV.get() {
        for key in keys {
            command.env_remove(key);
        }
    }
}

fn configure_environment(dmabuf_main_device: Option<libc::dev_t>) -> Vec<&'static str> {
    let mut keys = Vec::with_capacity(6);
    let backend_overridden = env::var_os("WGPU_BACKEND").is_some();
    let power_overridden = env::var_os("WGPU_POWER_PREF").is_some();

    let explicit_gpu_override = power_overridden
        || [
            "WGPU_ADAPTER_NAME",
            "VK_DRIVER_FILES",
            "VK_ICD_FILENAMES",
            "VK_ADD_DRIVER_FILES",
            "VK_LOADER_DRIVERS_SELECT",
            "VK_LOADER_DRIVERS_DISABLE",
            "VK_LOADER_DEVICE_SELECT",
            "DRI_PRIME",
            "MESA_VK_DEVICE_SELECT",
            "MESA_LOADER_DRIVER_OVERRIDE",
            "__NV_PRIME_RENDER_OFFLOAD",
            "__NV_PRIME_RENDER_OFFLOAD_PROVIDER",
            "__EGL_VENDOR_LIBRARY_FILENAMES",
            "__EGL_VENDOR_LIBRARY_DIRS",
        ]
        .iter()
        .any(|name| env::var_os(name).is_some());

    let explicit_layer_override = [
        "VK_LOADER_LAYERS_DISABLE",
        "VK_LOADER_LAYERS_ENABLE",
        "VK_LOADER_LAYERS_ALLOW",
        "VK_INSTANCE_LAYERS",
    ]
    .iter()
    .any(|name| env::var_os(name).is_some());

    // Block implicit Vulkan layers (NVIDIA Optimus/present layers, Mesa device_select,
    // third-party overlays) unless the user explicitly configured Vulkan layers or offload.
    if !explicit_gpu_override && !explicit_layer_override {
        unsafe { env::set_var("VK_LOADER_LAYERS_DISABLE", "~implicit~") };
        keys.push("VK_LOADER_LAYERS_DISABLE");
    }

    if explicit_gpu_override {
        let _ = PRIMARY_GPU.set(None);
        if !power_overridden {
            unsafe { env::set_var("WGPU_POWER_PREF", "low") };
            keys.push("WGPU_POWER_PREF");
        }
        return keys;
    }

    let aq_devices = env::var("AQ_DRM_DEVICES").ok();
    let primary = detect_primary_gpu(
        Path::new("/sys/class/drm"),
        Path::new("/sys/dev/char"),
        aq_devices.as_deref(),
        dmabuf_main_device,
    );

    let is_discrete = primary.as_ref().is_some_and(|g| g.is_discrete_primary);
    if !power_overridden && !is_discrete {
        unsafe { env::set_var("WGPU_POWER_PREF", "low") };
        keys.push("WGPU_POWER_PREF");
    }

    let Some(gpu) = primary else {
        let _ = PRIMARY_GPU.set(None);
        return keys;
    };

    let candidates = driver_candidates(gpu.vendor_id, &gpu.driver);

    // Pin Mesa DRI_PRIME + GLVND EGL vendor library without touching secondary GPUs.
    let uses_mesa_egl = matches!(gpu.vendor_id, VENDOR_INTEL | VENDOR_AMD | VENDOR_VIRTIO)
        || (gpu.vendor_id == VENDOR_NVIDIA && is_open_nvidia_driver(&gpu.driver));

    if uses_mesa_egl {
        if gpu.vendor_id != VENDOR_VIRTIO && is_valid_pci_bdf(&gpu.pci_bdf) {
            let prime = format!("pci-{}", gpu.pci_bdf.replace([':', '.'], "_"));
            unsafe { env::set_var("DRI_PRIME", prime) };
            keys.push("DRI_PRIME");
        }
        if Path::new(MESA_EGL_VENDOR_JSON).is_file() {
            unsafe { env::set_var("__EGL_VENDOR_LIBRARY_FILENAMES", MESA_EGL_VENDOR_JSON) };
            keys.push("__EGL_VENDOR_LIBRARY_FILENAMES");
        }
    } else if gpu.vendor_id == VENDOR_NVIDIA
        && is_proprietary_nvidia_driver(&gpu.driver)
        && Path::new(NVIDIA_EGL_VENDOR_JSON).is_file()
    {
        unsafe { env::set_var("__EGL_VENDOR_LIBRARY_FILENAMES", NVIDIA_EGL_VENDOR_JSON) };
        keys.push("__EGL_VENDOR_LIBRARY_FILENAMES");
    }

    if !candidates.is_empty() {
        let drivers: Vec<_> = candidates
            .iter()
            .copied()
            .filter(|candidate| Path::new(candidate).is_file())
            .collect();
        if !drivers.is_empty() {
            unsafe { env::set_var("VK_DRIVER_FILES", drivers.join(":")) };
            keys.push("VK_DRIVER_FILES");
        } else if !backend_overridden {
            unsafe { env::set_var("WGPU_BACKEND", "gl") };
            keys.push("WGPU_BACKEND");
        }
    }

    let _ = PRIMARY_GPU.set(Some(gpu));
    keys
}

/// 3-tier zero-wakeup primary GPU discovery:
/// 1. First existing valid DRM card/render node in `AQ_DRM_DEVICES`.
/// 2. Wayland `zwp_linux_dmabuf_v1` `main_device` `dev_t` resolved via `/sys/dev/char`.
/// 3. Zero-wakeup `/sys/class/drm` fallback (single real GPU -> single `boot_vga=1` ->
///    single runtime-PM `active` real GPU; never reads DRM connector status files).
fn detect_primary_gpu(
    drm_root: &Path,
    sys_dev_char: &Path,
    aq_devices: Option<&str>,
    dmabuf_main_device: Option<libc::dev_t>,
) -> Option<PrimaryGpu> {
    // 1. Honor AQ_DRM_DEVICES set by Hyprland (scan in priority order, skipping absent nodes).
    if let Some(aq_devices) = aq_devices {
        for raw_entry in aq_devices.split(':') {
            let trimmed = raw_entry.trim();
            if trimmed.is_empty() {
                continue;
            }
            if let Ok(real) = fs::canonicalize(Path::new(trimmed))
                && let Some(name) = real.file_name().and_then(|s| s.to_str())
                && is_drm_node_name(name)
                && let Some(info) = read_sysfs_device_info(&drm_root.join(name).join("device"))
            {
                return Some(info.into_primary());
            }
        }
    }

    // 2. Wayland compositor's linux-dmabuf main_device (works even if systemd --user
    //    did not inherit AQ_DRM_DEVICES).
    if let Some(dev) = dmabuf_main_device {
        let major = dev_major(dev);
        let minor = dev_minor(dev);
        let sys_device = sys_dev_char.join(format!("{major}:{minor}")).join("device");
        if let Some(info) = read_sysfs_device_info(&sys_device) {
            return Some(info.into_primary());
        }
    }

    // 3. Zero-wakeup sysfs fallback on /sys/class/drm/card*.
    let mut cards: Vec<SysfsDeviceInfo> = fs::read_dir(drm_root)
        .ok()?
        .filter_map(Result::ok)
        .filter_map(|entry| {
            let name = entry.file_name();
            let name_str = name.to_str()?;
            if !is_card_name(name_str) {
                return None;
            }
            read_sysfs_device_info(&drm_root.join(name_str).join("device"))
        })
        .collect();

    if cards.is_empty() {
        return None;
    }

    // Exclude simpledrm/efifb fallbacks and unaccelerated server BMC drivers when real GPUs exist.
    let real_cards: Vec<SysfsDeviceInfo> = cards
        .iter()
        .filter(|c| !is_fallback_or_bmc_driver(&c.driver))
        .cloned()
        .collect();
    if !real_cards.is_empty() {
        cards = real_cards;
    }

    if cards.len() == 1 {
        return Some(cards.swap_remove(0).into_primary());
    }

    let boot_cards: Vec<SysfsDeviceInfo> = cards.iter().filter(|c| c.boot_vga == 1).cloned().collect();
    if boot_cards.len() == 1 {
        return Some(boot_cards[0].clone().into_primary());
    }

    let active_cards: Vec<SysfsDeviceInfo> = cards
        .iter()
        .filter(|c| c.runtime_status == "active")
        .cloned()
        .collect();
    if active_cards.len() == 1 {
        return Some(active_cards[0].clone().into_primary());
    }

    None
}

impl SysfsDeviceInfo {
    fn into_primary(self) -> PrimaryGpu {
        let is_discrete_primary = match self.vendor_id {
            VENDOR_NVIDIA => true,
            // Intel integrated GPUs always sit on PCI bus 00; Intel Arc dGPUs sit behind a bridge (bus > 0).
            VENDOR_INTEL => parse_pci_bus(&self.pci_bdf).is_some_and(|bus| bus > 0),
            _ => false,
        };
        PrimaryGpu {
            vendor_id: self.vendor_id,
            device_id: self.device_id,
            driver: self.driver,
            pci_bdf: self.pci_bdf,
            is_discrete_primary,
        }
    }
}

fn read_sysfs_device_info(sys_device: &Path) -> Option<SysfsDeviceInfo> {
    let vendor_str = fs::read_to_string(sys_device.join("vendor")).ok()?;
    let vendor_id = parse_hex_u32(&vendor_str)?;

    let device_id = fs::read_to_string(sys_device.join("device"))
        .ok()
        .and_then(|s| parse_hex_u32(&s))
        .unwrap_or(0);

    let driver = fs::read_link(sys_device.join("driver"))
        .ok()
        .and_then(|p| p.file_name().map(|f| f.to_string_lossy().into_owned()))
        .unwrap_or_default()
        .to_ascii_lowercase();

    let pci_bdf = fs::canonicalize(sys_device)
        .ok()?
        .file_name()?
        .to_string_lossy()
        .into_owned();

    let boot_vga = fs::read_to_string(sys_device.join("boot_vga"))
        .ok()
        .and_then(|s| s.trim().parse::<u8>().ok())
        .unwrap_or(0);

    let runtime_status = fs::read_to_string(sys_device.join("power").join("runtime_status"))
        .ok()
        .map(|s| s.trim().to_ascii_lowercase())
        .unwrap_or_default();

    Some(SysfsDeviceInfo {
        vendor_id,
        device_id,
        driver,
        pci_bdf,
        boot_vga,
        runtime_status,
    })
}

fn parse_hex_u32(raw: &str) -> Option<u32> {
    let trimmed = raw.trim();
    let hex = trimmed
        .strip_prefix("0x")
        .or_else(|| trimmed.strip_prefix("0X"))
        .unwrap_or(trimmed);
    u32::from_str_radix(hex, 16).ok()
}

fn is_card_name(name: &str) -> bool {
    name.strip_prefix("card")
        .is_some_and(|index| !index.is_empty() && index.bytes().all(|b| b.is_ascii_digit()))
}

fn is_drm_node_name(name: &str) -> bool {
    is_card_name(name)
        || name
            .strip_prefix("renderD")
            .is_some_and(|index| !index.is_empty() && index.bytes().all(|b| b.is_ascii_digit()))
}

fn is_valid_pci_bdf(bdf: &str) -> bool {
    let mut parts = bdf.split([':', '.']);
    matches!(
        (
            parts.next(),
            parts.next(),
            parts.next(),
            parts.next(),
            parts.next()
        ),
        (Some(d), Some(b), Some(dev), Some(f), None)
            if !d.is_empty()
                && !b.is_empty()
                && !dev.is_empty()
                && !f.is_empty()
                && d.bytes().all(|c| c.is_ascii_hexdigit())
                && b.bytes().all(|c| c.is_ascii_hexdigit())
                && dev.bytes().all(|c| c.is_ascii_hexdigit())
                && f.bytes().all(|c| c.is_ascii_hexdigit())
    )
}

fn parse_pci_bus(bdf: &str) -> Option<u32> {
    if !is_valid_pci_bdf(bdf) {
        return None;
    }
    let bus = bdf.split(':').nth(1)?;
    u32::from_str_radix(bus, 16).ok()
}

fn is_fallback_or_bmc_driver(driver: &str) -> bool {
    FALLBACK_DRIVERS.contains(&driver) || BMC_DRIVERS.contains(&driver)
}

fn is_open_nvidia_driver(driver: &str) -> bool {
    matches!(driver, "nouveau" | "nova" | "nova_drm" | "nova_core")
}

fn is_proprietary_nvidia_driver(driver: &str) -> bool {
    matches!(driver, "nvidia" | "nvidia_drm")
}

/// Decodes Linux `dev_t` major number matching `<sys/sysmacros.h>` (`gnu_dev_major`).
pub const fn dev_major(dev: libc::dev_t) -> u32 {
    (((dev & 0x0000_0000_000f_ff00) >> 8) | ((dev & 0xffff_f000_0000_0000) >> 32)) as u32
}

/// Decodes Linux `dev_t` minor number matching `<sys/sysmacros.h>` (`gnu_dev_minor`).
pub const fn dev_minor(dev: libc::dev_t) -> u32 {
    ((dev & 0x0000_0000_0000_00ff) | ((dev & 0x0000_0fff_fff0_0000) >> 12)) as u32
}

fn driver_candidates(vendor_id: u32, driver: &str) -> &'static [&'static str] {
    match vendor_id {
        VENDOR_INTEL => &[
            "/usr/share/vulkan/icd.d/intel_icd.x86_64.json",
            "/usr/share/vulkan/icd.d/intel_icd.json",
            "/usr/share/vulkan/icd.d/intel_hasvk_icd.x86_64.json",
            "/usr/share/vulkan/icd.d/intel_hasvk_icd.json",
        ],
        VENDOR_AMD => &[
            "/usr/share/vulkan/icd.d/radeon_icd.x86_64.json",
            "/usr/share/vulkan/icd.d/radeon_icd.json",
            "/usr/share/vulkan/icd.d/amd_icd64.json",
        ],
        VENDOR_NVIDIA => {
            if is_open_nvidia_driver(driver) {
                &[
                    "/usr/share/vulkan/icd.d/nouveau_icd.x86_64.json",
                    "/usr/share/vulkan/icd.d/nouveau_icd.json",
                ]
            } else if is_proprietary_nvidia_driver(driver) {
                &[
                    "/usr/share/vulkan/icd.d/nvidia_icd.x86_64.json",
                    "/usr/share/vulkan/icd.d/nvidia_icd.json",
                ]
            } else {
                &[]
            }
        }
        VENDOR_VIRTIO => &[
            "/usr/share/vulkan/icd.d/virtio_icd.x86_64.json",
            "/usr/share/vulkan/icd.d/virtio_icd.json",
        ],
        _ => &[],
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::sync::atomic::{AtomicUsize, Ordering};

    static SEQ: AtomicUsize = AtomicUsize::new(0);

    fn make_dev(major: u32, minor: u32) -> libc::dev_t {
        let ma = u64::from(major);
        let mi = u64::from(minor);
        ((ma & 0x0000_0fff) << 8)
            | ((ma & 0xffff_f000) << 32)
            | (mi & 0x0000_00ff)
            | ((mi & 0xffff_ff00) << 12)
    }

    fn write_fake_pci_gpu(
        pci_root: &Path,
        bdf: &str,
        vendor: &str,
        device: &str,
        driver: &str,
        boot_vga: &str,
        runtime_status: &str,
    ) -> std::path::PathBuf {
        let pci_dir = pci_root.join(bdf);
        fs::create_dir_all(pci_dir.join("power")).unwrap();
        fs::write(pci_dir.join("vendor"), vendor).unwrap();
        fs::write(pci_dir.join("device"), device).unwrap();
        fs::write(pci_dir.join("boot_vga"), boot_vga).unwrap();
        fs::write(pci_dir.join("power").join("runtime_status"), runtime_status).unwrap();
        let drv_target = pci_root.join(format!("drv_{driver}"));
        let _ = fs::create_dir_all(&drv_target);
        let _ = fs::remove_file(pci_dir.join("driver"));
        std::os::unix::fs::symlink(pci_root.join(driver), pci_dir.join("driver")).unwrap();
        pci_dir
    }

    #[test]
    fn dev_major_and_minor_decode_standard_and_extended_ids() {
        let drm_render = make_dev(226, 128);
        assert_eq!(dev_major(drm_render), 226);
        assert_eq!(dev_minor(drm_render), 128);

        let extended = make_dev(0x12345, 0x6789a);
        assert_eq!(dev_major(extended), 0x12345);
        assert_eq!(dev_minor(extended), 0x6789a);
    }

    #[test]
    fn three_tier_gpu_discovery_covers_aq_dmabuf_and_zero_wakeup_sysfs() {
        let id = SEQ.fetch_add(1, Ordering::Relaxed);
        let root = env::temp_dir().join(format!("dusky-waves-gpu-{}-{id}", std::process::id()));
        let _ = fs::remove_dir_all(&root);
        let drm = root.join("drm");
        let dev_char = root.join("dev_char");
        let pci = root.join("pci");
        fs::create_dir_all(&drm).unwrap();
        fs::create_dir_all(&dev_char).unwrap();
        fs::create_dir_all(&pci).unwrap();

        let intel_pci = write_fake_pci_gpu(
            &pci,
            "0000:00:02.0",
            "0x8086\n",
            "0x46a6\n",
            "i915",
            "1\n",
            "active\n",
        );
        let nv_pci = write_fake_pci_gpu(
            &pci,
            "0000:01:00.0",
            "0x10de\n",
            "0x25a0\n",
            "nvidia",
            "0\n",
            "suspended\n",
        );

        fs::create_dir_all(drm.join("card0")).unwrap();
        std::os::unix::fs::symlink(&intel_pci, drm.join("card0").join("device")).unwrap();
        fs::create_dir_all(drm.join("card1")).unwrap();
        std::os::unix::fs::symlink(&nv_pci, drm.join("card1").join("device")).unwrap();

        fs::create_dir_all(dev_char.join("226:128")).unwrap();
        std::os::unix::fs::symlink(&intel_pci, dev_char.join("226:128").join("device")).unwrap();
        fs::create_dir_all(dev_char.join("226:129")).unwrap();
        std::os::unix::fs::symlink(&nv_pci, dev_char.join("226:129").join("device")).unwrap();

        // Tier 1: AQ_DRM_DEVICES skips missing leading entries and resolves next valid card.
        let aq = format!(
            "/nonexistent/card9:{}:{}",
            drm.join("card0").display(),
            drm.join("card1").display()
        );
        let g1 = detect_primary_gpu(&drm, &dev_char, Some(&aq), None).unwrap();
        assert_eq!(g1.vendor_id, VENDOR_INTEL);
        assert_eq!(g1.device_id, 0x46a6);
        assert_eq!(g1.pci_bdf, "0000:00:02.0");
        assert!(!g1.is_discrete_primary);

        // Tier 1 with NVIDIA primary flags discrete primary.
        let aq_nv = format!(
            "{}:{}",
            drm.join("card1").display(),
            drm.join("card0").display()
        );
        let g_nv = detect_primary_gpu(&drm, &dev_char, Some(&aq_nv), None).unwrap();
        assert_eq!(g_nv.vendor_id, VENDOR_NVIDIA);
        assert!(g_nv.is_discrete_primary);

        // Tier 2: Wayland linux-dmabuf main_device resolves when AQ_DRM_DEVICES is unset.
        let g2 = detect_primary_gpu(&drm, &dev_char, None, Some(make_dev(226, 128))).unwrap();
        assert_eq!(g2.vendor_id, VENDOR_INTEL);
        assert_eq!(g2.device_id, 0x46a6);

        // Tier 3a: Zero-wakeup sysfs boot_vga=1 resolves Intel without waking suspended NVIDIA.
        let g3 = detect_primary_gpu(&drm, &dev_char, None, None).unwrap();
        assert_eq!(g3.vendor_id, VENDOR_INTEL);

        // Tier 3b: When boot_vga is tied (both 0), single runtime-PM "active" GPU wins.
        fs::write(intel_pci.join("boot_vga"), "0\n").unwrap();
        let g4 = detect_primary_gpu(&drm, &dev_char, None, None).unwrap();
        assert_eq!(g4.vendor_id, VENDOR_INTEL);

        // Tier 3c: When both boot_vga and runtime_status are tied, return None rather than guessing.
        fs::write(nv_pci.join("power").join("runtime_status"), "active\n").unwrap();
        assert!(detect_primary_gpu(&drm, &dev_char, None, None).is_none());

        let _ = fs::remove_dir_all(&root);
    }

    #[test]
    fn installed_driver_candidates_cover_vendor_and_driver_variants() {
        let intel = driver_candidates(VENDOR_INTEL, "i915");
        assert!(intel.iter().any(|p| p.contains("intel_icd")));
        assert!(intel.iter().any(|p| p.contains("intel_hasvk")));
        assert!(
            driver_candidates(VENDOR_AMD, "amdgpu")
                .iter()
                .any(|p| p.contains("radeon"))
        );
        assert!(
            driver_candidates(VENDOR_NVIDIA, "nouveau")
                .iter()
                .all(|p| p.contains("nouveau"))
        );
        assert!(
            driver_candidates(VENDOR_NVIDIA, "nvidia")
                .iter()
                .all(|p| p.contains("nvidia"))
        );
        assert!(
            driver_candidates(VENDOR_VIRTIO, "virtio_gpu")
                .iter()
                .all(|p| p.contains("virtio"))
        );
        assert!(driver_candidates(0x9999, "unknown").is_empty());
    }
}
