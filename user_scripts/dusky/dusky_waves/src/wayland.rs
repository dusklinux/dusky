//! Wayland `zwlr_layer_shell_v1` surface lifecycle, multi-monitor output tracking,
//! `wp_fractional_scale_v1` + `wp_viewporter` sizing, `wl_surface.frame()` pacing,
//! GPU (`wgpu` 27) surface binding, and triple-buffered `wl_shm` software swapchains.
//!
//! Ownership & destruction invariant: every [`GpuSurface`] borrows raw `wl_display`
//! and `wl_surface` pointers and is dropped strictly before its `LayerSurface` and
//! before the Wayland [`Connection`] closes (both in [`WaylandManager::shutdown`]
//! and in Rust field drop order).

use crate::config::{Config, LayerMode, MonitorMode, Position};
use crate::dsp::DspFrame;
use crate::hyprland;
use crate::render::gpu_renderer::{GpuContext, GpuSurface, WaylandRawHandles};
use crate::render::sw_renderer::SwRenderer;
use crate::render::{MAX_RIPPLES, RenderOutcome, RendererKind, SurfaceDimensions};
use crate::theme::Colors;
use calloop::{LoopHandle, RegistrationToken};
use calloop_wayland_source::WaylandSource;
use smithay_client_toolkit::compositor::{CompositorHandler, CompositorState};
use smithay_client_toolkit::output::{OutputHandler, OutputInfo, OutputState};
use smithay_client_toolkit::registry::{ProvidesRegistryState, RegistryState};
use smithay_client_toolkit::shell::WaylandSurface;
use smithay_client_toolkit::shell::wlr_layer::{
    Anchor, KeyboardInteractivity, Layer, LayerShell, LayerShellHandler, LayerSurface,
    LayerSurfaceConfigure,
};
use smithay_client_toolkit::shm::{Shm, ShmHandler};
use smithay_client_toolkit::{
    delegate_compositor, delegate_layer, delegate_output, delegate_registry, delegate_shm,
    registry_handlers,
};
use std::collections::{HashMap, HashSet};
use std::ffi::c_void;
use std::os::fd::{AsFd, FromRawFd, OwnedFd};
use std::ptr::{self, NonNull};
use std::time::{Duration, Instant};
use wayland_client::backend::ObjectId;
use wayland_client::globals::registry_queue_init;
use wayland_client::protocol::{wl_buffer, wl_output, wl_region, wl_shm, wl_shm_pool, wl_surface};
use wayland_client::{Connection, Dispatch, Proxy, QueueHandle};
use wayland_protocols::wp::fractional_scale::v1::client::{
    wp_fractional_scale_manager_v1, wp_fractional_scale_v1,
};
use wayland_protocols::wp::linux_dmabuf::zv1::client::{
    zwp_linux_dmabuf_feedback_v1, zwp_linux_dmabuf_v1,
};
use wayland_protocols::wp::viewporter::client::{wp_viewport, wp_viewporter};

/// Number of reusable `wl_shm` buffers per output for non-blocking software presentation.
const SHM_BUFFER_COUNT: usize = 3;

/// Private user-data tags preventing any `Dispatch` impl collision with SCTK macros.
#[derive(Debug, Clone, Copy)]
struct EmptyRegionTag;

#[derive(Debug, Clone, Copy)]
struct ShmPoolTag;

#[derive(Debug, Clone, Copy)]
struct ViewporterTag;

#[derive(Debug, Clone, Copy)]
struct ViewportTag;

#[derive(Debug, Clone, Copy)]
struct FractionalScaleMgrTag;

#[derive(Debug, Clone, Copy)]
struct DmabufTag;

#[derive(Debug, Clone, Copy)]
struct DmabufFeedbackTag;

#[derive(Debug, Clone, Copy)]
struct ShmBufferTag {
    output_id: u32,
    generation: u64,
    slot_index: usize,
}

/// Summary of Wayland protocol events accumulated during a dispatch cycle.
#[derive(Debug, Default, Clone, Copy, PartialEq, Eq)]
pub struct WaylandEvents {
    pub outputs_changed: bool,
    pub surfaces_configured: bool,
    pub frame_done: bool,
    pub surface_closed: bool,
}

impl WaylandEvents {
    /// Returns `true` if any Wayland state transition occurred.
    pub const fn any(self) -> bool {
        self.outputs_changed || self.surfaces_configured || self.frame_done || self.surface_closed
    }
}

/// Summary returned after rendering a frame batch across all ready output surfaces.
#[derive(Debug, Default, Clone, Copy, PartialEq, Eq)]
pub struct RenderBatchReport {
    /// Number of surfaces that received a new GPU or SHM frame this tick.
    pub rendered: usize,
    /// Number of configured, open surfaces eligible for rendering.
    pub configured_surfaces: usize,
    /// `true` if every configured surface has completed a transparent idle clear.
    pub all_idle_cleared: bool,
    /// `true` if GPU rendering failed during this batch and switched to software fallback.
    pub fell_back_to_software: bool,
}

/// Per-surface readiness summary for VSync-tolerant frame pacing.
#[derive(Debug, Default, Clone, Copy, PartialEq, Eq)]
pub struct PacingProbe {
    /// Number of ready surfaces whose target frame interval (within tolerance) has elapsed.
    pub due_count: usize,
    /// Shortest remaining delay among ready surfaces that are not yet due.
    pub next_ready_delay: Option<Duration>,
}

/// Snapshot of a tracked Wayland output for diagnostics and status reporting.
#[derive(Debug, Clone, PartialEq)]
pub struct OutputSummary {
    pub id: u32,
    pub name: String,
    pub logical_size: (u32, u32),
    pub physical_size: (u32, u32),
    pub scale_factor: f32,
}

/// Opaque Wayland `calloop` source handle returned by [`WaylandManager::connect`].
pub struct WaylandRegistration {
    source: WaylandSource<WaylandManager>,
}

impl WaylandRegistration {
    /// Registers the Wayland display event queue into the daemon's `calloop` event loop.
    pub fn register<D, G, C>(
        self,
        handle: &LoopHandle<'_, D>,
        mut get_wayland: G,
        mut on_events: C,
    ) -> Result<RegistrationToken, String>
    where
        D: 'static,
        G: FnMut(&mut D) -> &mut WaylandManager + 'static,
        C: FnMut(&mut D, WaylandEvents) + 'static,
    {
        handle
            .insert_source(self.source, move |_, queue, data: &mut D| {
                let dispatched = queue.dispatch_pending(get_wayland(data))?;
                let events = get_wayland(data).take_pending_events();
                if events.any() {
                    on_events(data, events);
                }
                Ok(dispatched)
            })
            .map_err(|err| format!("Failed inserting Wayland source into calloop: {err}"))
    }
}

/// Computed `zwlr_layer_surface_v1` layout parameters for an output.
#[derive(Debug, Clone, Copy, PartialEq)]
struct LayerLayout {
    layer: Layer,
    anchor: Anchor,
    /// Margins in `(top, right, bottom, left)` order matching `LayerSurface::set_margin`.
    margins: (i32, i32, i32, i32),
    /// Logical `(width, height)` passed to `LayerSurface::set_size` (0 on dual-anchored axes).
    requested_size: (u32, u32),
    /// Logical height of the visualizer content band inside the surface.
    content_height: f32,
}

/// One buffer slot inside a triple-buffered [`ShmSwapchain`].
struct ShmSlot {
    buffer: wl_buffer::WlBuffer,
    offset: usize,
    busy: bool,
}

/// Triple-buffered `wl_shm` `ARGB8888` swapchain backed by a single `memfd_create` mapping.
///
/// Steady-state rendering performs zero heap allocations and zero syscalls; buffers
/// are recycled strictly upon receiving `wl_buffer::Event::Release`.
struct ShmSwapchain {
    width: u32,
    height: u32,
    slot_bytes: usize,
    generation: u64,
    pool: wl_shm_pool::WlShmPool,
    mmap_ptr: NonNull<c_void>,
    mmap_len: usize,
    slots: Vec<ShmSlot>,
}

impl ShmSwapchain {
    fn new(
        shm: &wl_shm::WlShm,
        qh: &QueueHandle<WaylandManager>,
        output_id: u32,
        generation: u64,
        width: u32,
        height: u32,
    ) -> Result<Self, String> {
        let w = width.max(1);
        let h = height.max(1);
        let stride = w
            .checked_mul(4)
            .ok_or_else(|| "SHM stride overflow".to_string())?;
        let slot_bytes = (stride as usize)
            .checked_mul(h as usize)
            .ok_or_else(|| "SHM slot size overflow".to_string())?;
        let total_bytes = slot_bytes
            .checked_mul(SHM_BUFFER_COUNT)
            .ok_or_else(|| "SHM pool size overflow".to_string())?;
        if total_bytes > i32::MAX as usize {
            return Err(format!("SHM pool too large ({total_bytes} bytes)"));
        }

        let raw_fd = unsafe { libc::memfd_create(c"dusky_waves_shm".as_ptr(), libc::MFD_CLOEXEC) };
        if raw_fd < 0 {
            return Err(format!(
                "memfd_create failed: {}",
                std::io::Error::last_os_error()
            ));
        }
        // SAFETY: `raw_fd` was just returned as a valid owned file descriptor.
        let fd = unsafe { OwnedFd::from_raw_fd(raw_fd) };

        if unsafe { libc::ftruncate(raw_fd, total_bytes as libc::off_t) } < 0 {
            return Err(format!(
                "ftruncate on SHM memfd failed: {}",
                std::io::Error::last_os_error()
            ));
        }

        let mapped = unsafe {
            libc::mmap(
                ptr::null_mut(),
                total_bytes,
                libc::PROT_READ | libc::PROT_WRITE,
                libc::MAP_SHARED,
                raw_fd,
                0,
            )
        };
        if mapped == libc::MAP_FAILED {
            return Err(format!(
                "mmap on SHM memfd failed: {}",
                std::io::Error::last_os_error()
            ));
        }
        let Some(mmap_ptr) = NonNull::new(mapped) else {
            unsafe {
                let _ = libc::munmap(mapped, total_bytes);
            }
            return Err("mmap returned null pointer".to_string());
        };

        let pool = shm.create_pool(fd.as_fd(), total_bytes as i32, qh, ShmPoolTag);
        // Wayland dup'd the fd into the wire queue and mmap retains the pages.
        drop(fd);

        let mut slots = Vec::with_capacity(SHM_BUFFER_COUNT);
        for slot_index in 0..SHM_BUFFER_COUNT {
            let offset = slot_index * slot_bytes;
            let buffer = pool.create_buffer(
                offset as i32,
                w as i32,
                h as i32,
                stride as i32,
                wl_shm::Format::Argb8888,
                qh,
                ShmBufferTag {
                    output_id,
                    generation,
                    slot_index,
                },
            );
            slots.push(ShmSlot {
                buffer,
                offset,
                busy: false,
            });
        }

        Ok(Self {
            width: w,
            height: h,
            slot_bytes,
            generation,
            pool,
            mmap_ptr,
            mmap_len: total_bytes,
            slots,
        })
    }

    const fn matches_size(&self, width: u32, height: u32) -> bool {
        self.width == width && self.height == height
    }

    fn mark_released(&mut self, generation: u64, slot_index: usize) {
        if self.generation == generation
            && let Some(slot) = self.slots.get_mut(slot_index)
        {
            slot.busy = false;
        }
    }

    /// Acquires the next non-busy buffer slot and its mutable BGRA byte slice.
    fn acquire_free_slot(&mut self) -> Option<(usize, &mut [u8])> {
        let idx = self.slots.iter().position(|slot| !slot.busy)?;
        let offset = self.slots[idx].offset;
        // SAFETY: `mmap_ptr` maps `mmap_len` writable bytes; `offset + slot_bytes <= mmap_len`
        // and `&mut self` guarantees exclusive access while the slot is not busy.
        let slice = unsafe {
            std::slice::from_raw_parts_mut(
                self.mmap_ptr.as_ptr().cast::<u8>().add(offset),
                self.slot_bytes,
            )
        };
        Some((idx, slice))
    }

    fn commit_slot(&mut self, idx: usize, surface: &wl_surface::WlSurface) {
        if let Some(slot) = self.slots.get_mut(idx) {
            slot.busy = true;
            surface.attach(Some(&slot.buffer), 0, 0);
            surface.damage_buffer(0, 0, self.width as i32, self.height as i32);
        }
    }
}

impl Drop for ShmSwapchain {
    fn drop(&mut self) {
        for slot in &self.slots {
            slot.buffer.destroy();
        }
        self.pool.destroy();
        unsafe {
            let _ = libc::munmap(self.mmap_ptr.as_ptr(), self.mmap_len);
        }
    }
}

/// Per-output Wayland layer surface and attached rendering targets.
///
/// Field declaration order enforces safe drop order:
/// 1. `gpu_surface` (`wgpu::Surface` borrowing `wl_surface`)
/// 2. `shm_swapchain` (`wl_buffer`s + `wl_shm_pool`)
/// 3. `fractional_scale_obj` & `viewport`
/// 4. `layer_surface` (`zwlr_layer_surface_v1` + `wl_surface`)
struct ManagedSurface {
    gpu_surface: Option<GpuSurface>,
    shm_swapchain: Option<ShmSwapchain>,
    fractional_scale_obj: Option<wp_fractional_scale_v1::WpFractionalScaleV1>,
    viewport: Option<wp_viewport::WpViewport>,
    layer_surface: LayerSurface,
    surface_id: ObjectId,
    connector_name: String,
    logical_x: i32,
    logical_y: i32,
    monitor_logical_w: u32,
    monitor_logical_h: u32,
    logical_w: u32,
    logical_h: u32,
    integer_scale: i32,
    fractional_scale_120: Option<u32>,
    applied_layout: LayerLayout,
    configured: bool,
    closed: bool,
    frame_pending: bool,
    shm_waiting_for_release: bool,
    rendered_idle_clear: bool,
    needs_viewport_update: bool,
    last_render_time: Option<Instant>,
}

impl ManagedSurface {
    fn effective_scale(&self, has_viewporter: bool) -> f32 {
        if has_viewporter
            && let Some(s120) = self.fractional_scale_120
            && s120 > 0
        {
            return s120 as f32 / 120.0;
        }
        self.integer_scale.max(1) as f32
    }

    fn dimensions(&self, has_viewporter: bool) -> SurfaceDimensions {
        if has_viewporter
            && let Some(s120) = self.fractional_scale_120
            && s120 > 0
        {
            return SurfaceDimensions::from_fractional_scale_120(
                self.logical_w.max(1),
                self.logical_h.max(1),
                s120,
                self.applied_layout.content_height,
            );
        }
        SurfaceDimensions::new(
            self.logical_w.max(1),
            self.logical_h.max(1),
            self.integer_scale.max(1) as f32,
            self.applied_layout.content_height,
        )
    }

    fn is_ready(&self) -> bool {
        self.configured && !self.closed && !self.frame_pending && !self.shm_waiting_for_release
    }

    fn sync_viewport_and_scale(&mut self) {
        sync_viewport_and_scale_fields(
            self.layer_surface.wl_surface(),
            self.viewport.as_ref(),
            self.logical_w,
            self.logical_h,
            self.integer_scale,
            &mut self.needs_viewport_update,
        );
    }

    fn drop_gpu_surface(&mut self) {
        self.gpu_surface = None;
    }
}

fn sync_viewport_and_scale_fields(
    wl_surface: &wl_surface::WlSurface,
    viewport: Option<&wp_viewport::WpViewport>,
    logical_w: u32,
    logical_h: u32,
    integer_scale: i32,
    needs_viewport_update: &mut bool,
) {
    if !*needs_viewport_update || logical_w == 0 || logical_h == 0 {
        return;
    }
    if let Some(vp) = viewport {
        wl_surface.set_buffer_scale(1);
        vp.set_destination(logical_w as i32, logical_h as i32);
    } else {
        wl_surface.set_buffer_scale(integer_scale.max(1));
    }
    *needs_viewport_update = false;
}

impl Drop for ManagedSurface {
    fn drop(&mut self) {
        self.gpu_surface = None;
        self.shm_swapchain = None;
        if let Some(fs_obj) = self.fractional_scale_obj.take() {
            fs_obj.destroy();
        }
        if let Some(vp) = self.viewport.take() {
            vp.destroy();
        }
    }
}

/// Candidate Wayland output descriptor extracted from `OutputState`.
#[derive(Debug, Clone)]
struct TrackedOutput {
    id: u32,
    name: String,
    logical_x: i32,
    logical_y: i32,
    logical_w: u32,
    logical_h: u32,
    physical_w: u32,
    physical_h: u32,
    scale_factor: i32,
    wl_output: wl_output::WlOutput,
}

/// Owns the Wayland protocol state, per-output layer surfaces, shared GPU context,
/// and reusable `tiny-skia` software fallback renderer.
///
/// Field declaration order enforces safe drop order on shutdown:
/// `surfaces` -> `gpu_ctx` -> `sw_renderer` -> Wayland protocol objects -> `conn`.
pub struct WaylandManager {
    surfaces: HashMap<u32, ManagedSurface>,
    gpu_ctx: Option<GpuContext>,
    sw_renderer: SwRenderer,
    gpu_failed: bool,
    shm_generation: u64,

    namespace: String,
    apply_hyprland_rules: bool,
    last_blur_state: Option<bool>,
    dmabuf_main_device: Option<libc::dev_t>,
    pending_events: WaylandEvents,

    registry_state: RegistryState,
    output_state: OutputState,
    compositor_state: CompositorState,
    layer_shell: LayerShell,
    shm_state: Shm,
    viewporter: Option<wp_viewporter::WpViewporter>,
    fractional_scale_mgr: Option<wp_fractional_scale_manager_v1::WpFractionalScaleManagerV1>,
    qh: QueueHandle<Self>,
    conn: Connection,
}

impl WaylandManager {
    /// Connects to the active Wayland session, binds required globals (`wl_compositor`,
    /// `wl_shm`, `zwlr_layer_shell_v1`, `wl_output`) plus optional fractional-scale and
    /// viewporter managers, and runs initial roundtrips to populate outputs.
    pub fn connect(
        namespace: String,
        apply_hyprland_rules: bool,
    ) -> Result<(Self, WaylandRegistration), String> {
        let conn = Connection::connect_to_env()
            .map_err(|err| format!("Cannot connect to Wayland display: {err}"))?;
        let (globals, mut event_queue) = registry_queue_init::<Self>(&conn)
            .map_err(|err| format!("Failed initializing Wayland registry: {err}"))?;
        let qh = event_queue.handle();

        let registry_state = RegistryState::new(&globals);
        let output_state = OutputState::new(&globals, &qh);
        let compositor_state = CompositorState::bind(&globals, &qh)
            .map_err(|err| format!("Wayland compositor missing wl_compositor: {err}"))?;
        let layer_shell = LayerShell::bind(&globals, &qh).map_err(|err| {
            format!("Wayland compositor does not support zwlr_layer_shell_v1: {err}")
        })?;
        let shm_state = Shm::bind(&globals, &qh)
            .map_err(|err| format!("Wayland compositor missing wl_shm: {err}"))?;

        let viewporter = globals
            .bind::<wp_viewporter::WpViewporter, _, _>(&qh, 1..=1, ViewporterTag)
            .ok();
        let fractional_scale_mgr = globals
            .bind::<wp_fractional_scale_manager_v1::WpFractionalScaleManagerV1, _, _>(
                &qh,
                1..=1,
                FractionalScaleMgrTag,
            )
            .ok();
        let dmabuf = globals
            .bind::<zwp_linux_dmabuf_v1::ZwpLinuxDmabufV1, _, _>(&qh, 4..=5, DmabufTag)
            .ok();
        let dmabuf_feedback = dmabuf
            .as_ref()
            .map(|mgr| mgr.get_default_feedback(&qh, DmabufFeedbackTag));

        let mut manager = Self {
            surfaces: HashMap::new(),
            gpu_ctx: None,
            sw_renderer: SwRenderer::new(),
            gpu_failed: false,
            shm_generation: 0,
            namespace,
            apply_hyprland_rules,
            last_blur_state: None,
            dmabuf_main_device: None,
            pending_events: WaylandEvents::default(),
            registry_state,
            output_state,
            compositor_state,
            layer_shell,
            shm_state,
            viewporter,
            fractional_scale_mgr,
            qh,
            conn: conn.clone(),
        };

        // Two initial roundtrips populate wl_output geometry/modes, xdg-output logical sizes,
        // and the compositor's one-shot linux-dmabuf main_device feedback.
        event_queue
            .roundtrip(&mut manager)
            .map_err(|err| format!("Initial Wayland roundtrip failed: {err}"))?;
        event_queue
            .roundtrip(&mut manager)
            .map_err(|err| format!("Output discovery Wayland roundtrip failed: {err}"))?;

        if let Some(fb) = dmabuf_feedback {
            fb.destroy();
        }
        if let Some(mgr) = dmabuf {
            mgr.destroy();
        }
        let _ = conn.flush();
        manager.pending_events = WaylandEvents::default();

        let registration = WaylandRegistration {
            source: WaylandSource::new(conn, event_queue),
        };
        Ok((manager, registration))
    }

    /// Returns the compositor's `zwp_linux_dmabuf_v1` default feedback `main_device`, if reported.
    pub const fn main_device_dev_t(&self) -> Option<libc::dev_t> {
        self.dmabuf_main_device
    }

    /// Returns the active GPU adapter name when hardware rendering is initialized.
    pub fn gpu_adapter_name(&self) -> Option<&str> {
        self.gpu_ctx.as_ref().map(GpuContext::adapter_name)
    }

    /// Clears the cached Hyprland blur rule state so the next sync or reconcile re-applies it.
    pub fn invalidate_blur_cache(&mut self) {
        self.last_blur_state = None;
    }

    /// Re-applies the Hyprland blur rule if its cached state differs or was invalidated.
    pub fn sync_blur_rule(&mut self, glass_blur: bool) {
        self.apply_blur_if_changed(glass_blur);
    }

    /// Reconciles active layer surfaces, in-place anchors/margins/sizes, GPU/software mode,
    /// and the Hyprland glass-blur rule against `config` and effective `layer`.
    pub fn reconcile(&mut self, config: &Config, layer: LayerMode) {
        self.apply_blur_if_changed(config.glass_blur);

        // Drop any surfaces explicitly closed by the compositor before reconciling.
        let closed_ids: Vec<u32> = self
            .surfaces
            .iter()
            .filter_map(|(&id, ms)| ms.closed.then_some(id))
            .collect();
        for id in closed_ids {
            self.surfaces.remove(&id);
        }

        // Release GPU state promptly if rendering or GPU acceleration is disabled or faulted.
        if !config.enabled {
            self.surfaces.clear();
            self.release_all_gpu_resources();
            let _ = self.conn.flush();
            return;
        }
        if !config.gpu_acceleration || self.gpu_failed {
            self.release_all_gpu_resources();
        }

        let tracked = self.collect_tracked_outputs();
        let focused_name = match config.monitors {
            MonitorMode::Primary => hyprland::focused_monitor_name(),
            _ => None,
        };
        let target_ids = select_target_output_ids(
            &tracked,
            &config.monitors,
            focused_name.as_deref(),
            config.enabled,
        );
        let target_set: HashSet<u32> = target_ids.iter().copied().collect();

        // Remove surfaces for outputs that disconnected or no longer match MonitorMode.
        let remove_ids: Vec<u32> = self
            .surfaces
            .keys()
            .copied()
            .filter(|id| !target_set.contains(id))
            .collect();
        for id in remove_ids {
            self.surfaces.remove(&id);
        }

        for out in tracked {
            if !target_set.contains(&out.id) {
                continue;
            }
            let layout = compute_layer_layout(config, layer, out.logical_w, out.logical_h);

            if let Some(ms) = self.surfaces.get_mut(&out.id) {
                ms.connector_name = out.name;
                ms.logical_x = out.logical_x;
                ms.logical_y = out.logical_y;
                let mut needs_commit = false;

                if ms.integer_scale != out.scale_factor {
                    ms.integer_scale = out.scale_factor;
                    ms.needs_viewport_update = true;
                }
                if ms.monitor_logical_w != out.logical_w || ms.monitor_logical_h != out.logical_h {
                    ms.monitor_logical_w = out.logical_w;
                    ms.monitor_logical_h = out.logical_h;
                    needs_commit = true;
                }
                if ms.applied_layout != layout {
                    apply_layout_to_layer(&ms.layer_surface, layout);
                    ms.applied_layout = layout;
                    ms.needs_viewport_update = true;
                    needs_commit = true;
                }
                if needs_commit {
                    ms.rendered_idle_clear = false;
                    ms.last_render_time = None;
                    ms.layer_surface.commit();
                }
            } else {
                let managed = self.create_managed_surface(&out, layout);
                self.surfaces.insert(out.id, managed);
            }
        }

        let _ = self.conn.flush();
    }

    /// Marks every managed surface dirty so config, color, or idle-clear updates redraw promptly.
    pub fn on_visual_change(&mut self) {
        for ms in self.surfaces.values_mut() {
            ms.rendered_idle_clear = false;
            ms.last_render_time = None;
        }
    }

    /// Wakes idle-cleared surfaces on active audio without resetting per-surface FPS pacing.
    pub fn on_audio_activity(&mut self) {
        for ms in self.surfaces.values_mut() {
            ms.rendered_idle_clear = false;
        }
    }

    /// Clears a latched GPU failure (called when the user toggles `gpu_acceleration`).
    pub fn reset_gpu_failure(&mut self) {
        self.gpu_failed = false;
    }

    /// Probes per-surface pacing across all ready outputs without mutating state.
    pub fn probe_pacing(
        &self,
        now: Instant,
        interval: Duration,
        phase_tolerance: Duration,
        active_dsp: bool,
    ) -> PacingProbe {
        let mut probe = PacingProbe::default();
        for ms in self.surfaces.values() {
            if !ms.is_ready() {
                continue;
            }
            if !active_dsp && ms.rendered_idle_clear {
                continue;
            }
            match ms.last_render_time {
                None => {
                    probe.due_count += 1;
                }
                Some(last) => {
                    let elapsed = now.saturating_duration_since(last);
                    if elapsed.saturating_add(phase_tolerance) >= interval {
                        probe.due_count += 1;
                    } else {
                        let rem = interval.saturating_sub(elapsed);
                        probe.next_ready_delay = Some(match probe.next_ready_delay {
                            Some(prev) => prev.min(rem),
                            None => rem,
                        });
                    }
                }
            }
        }
        probe
    }

    /// Maps global logical compositor coordinates `(gx, gy)` to the matching active surface's
    /// `(output_id, norm_x, norm_y)` in `[0.0, 1.0]`.
    pub fn output_at_global_pos(&self, gx: f32, gy: f32) -> Option<(u32, f32, f32)> {
        if !gx.is_finite() || !gy.is_finite() {
            return None;
        }
        for (&id, ms) in &self.surfaces {
            if ms.closed || !ms.configured {
                continue;
            }
            let ox = ms.logical_x as f32;
            let oy = ms.logical_y as f32;
            let ow = ms.monitor_logical_w.max(1) as f32;
            let oh = ms.monitor_logical_h.max(1) as f32;
            if gx >= ox && gx < ox + ow && gy >= oy && gy < oy + oh {
                let norm_x = ((gx - ox) / ow).clamp(0.0, 1.0);
                let norm_y = ((gy - oy) / oh).clamp(0.0, 1.0);
                return Some((id, norm_x, norm_y));
            }
        }
        None
    }

    /// Renders `frame` (or a transparent idle clear when `None`) onto every ready output surface
    /// whose per-surface frame interval (within `phase_tolerance`) has elapsed.
    #[allow(clippy::too_many_arguments)]
    pub fn render_due<F>(
        &mut self,
        config: &Config,
        colors: &Colors,
        frame: Option<&DspFrame<'_>>,
        now: Instant,
        interval: Duration,
        phase_tolerance: Duration,
        mut ripples_for: F,
    ) -> RenderBatchReport
    where
        F: FnMut(u32) -> [[f32; 4]; MAX_RIPPLES],
    {
        let mut report = RenderBatchReport::default();

        if self.gpu_ctx.as_ref().is_some_and(GpuContext::is_faulted) {
            self.trigger_software_fallback();
            report.fell_back_to_software = true;
        }

        let want_gpu = config.gpu_acceleration && !self.gpu_failed;
        if !want_gpu && self.gpu_ctx.is_some() {
            self.release_all_gpu_resources();
        }

        let has_viewporter = self.viewporter.is_some();
        let output_ids: Vec<u32> = self.surfaces.keys().copied().collect();

        for id in output_ids {
            let Some((configured, closed, ready, idle_cleared, last_render, dims)) =
                self.surfaces.get(&id).map(|ms| {
                    (
                        ms.configured,
                        ms.closed,
                        ms.is_ready(),
                        ms.rendered_idle_clear,
                        ms.last_render_time,
                        ms.dimensions(has_viewporter),
                    )
                })
            else {
                continue;
            };

            if !configured || closed {
                continue;
            }
            report.configured_surfaces += 1;

            if frame.is_none() && idle_cleared {
                continue;
            }
            if !ready {
                continue;
            }

            let is_due = last_render.is_none_or(|last| {
                now.saturating_duration_since(last)
                    .saturating_add(phase_tolerance)
                    >= interval
            });
            if !is_due {
                continue;
            }

            let ripples = ripples_for(id);

            let mut used_gpu = false;
            if config.gpu_acceleration && !self.gpu_failed {
                if self.ensure_gpu_surface_for(id, dims) {
                    used_gpu = true;
                } else {
                    report.fell_back_to_software = true;
                }
            }

            if used_gpu {
                let (outcome, committed) =
                    self.render_surface_gpu(id, config, colors, frame, dims, &ripples);
                match outcome {
                    RenderOutcome::Presented => {
                        if let Some(ms) = self.surfaces.get_mut(&id) {
                            ms.last_render_time = Some(now);
                            if committed {
                                ms.rendered_idle_clear = frame.is_none();
                                report.rendered += 1;
                            }
                        }
                        continue;
                    }
                    RenderOutcome::FallbackToSoftware => {
                        self.trigger_software_fallback();
                        report.fell_back_to_software = true;
                        if committed {
                            if let Some(ms) = self.surfaces.get_mut(&id) {
                                ms.last_render_time = Some(now);
                            }
                            continue;
                        }
                        // Pre-present never ran (no orphaned frame callback); render via SHM now.
                    }
                }
            }

            if self.render_surface_shm(id, config, colors, frame, dims, &ripples) {
                report.rendered += 1;
                if let Some(ms) = self.surfaces.get_mut(&id) {
                    ms.rendered_idle_clear = frame.is_none();
                    ms.last_render_time = Some(now);
                }
            }
        }

        if report.rendered > 0 {
            let _ = self.conn.flush();
        }

        report.all_idle_cleared = self.all_idle_cleared();
        report
    }

    /// Returns `true` if at least one managed surface exists.
    pub fn has_active_surfaces(&self) -> bool {
        !self.surfaces.is_empty()
    }

    /// Returns `true` if at least one configured, open surface is ready for a new frame.
    pub fn has_ready_surface(&self) -> bool {
        self.surfaces.values().any(ManagedSurface::is_ready)
    }

    /// Returns `true` if every configured, open surface has completed its transparent idle clear.
    pub fn all_idle_cleared(&self) -> bool {
        self.surfaces
            .values()
            .filter(|ms| ms.configured && !ms.closed)
            .all(|ms| ms.rendered_idle_clear)
    }

    /// Reports the currently active rendering backend for `dusky_waves status`.
    pub fn renderer_kind(&self, config: &Config) -> RendererKind {
        if config.gpu_acceleration
            && !self.gpu_failed
            && let Some(ref ctx) = self.gpu_ctx
        {
            return ctx.kind();
        }
        RendererKind::Software
    }

    /// Returns sorted connector names of currently active visualizer outputs.
    pub fn active_output_names(&self) -> Vec<String> {
        let mut names: Vec<String> = self
            .surfaces
            .values()
            .filter(|ms| !ms.closed)
            .map(|ms| ms.connector_name.clone())
            .collect();
        names.sort();
        names
    }

    /// Returns a diagnostic snapshot of all currently discovered Wayland outputs.
    pub fn output_summaries(&self) -> Vec<OutputSummary> {
        let has_viewporter = self.viewporter.is_some();
        self.collect_tracked_outputs()
            .into_iter()
            .map(|out| {
                let scale = self
                    .surfaces
                    .get(&out.id)
                    .map(|ms| ms.effective_scale(has_viewporter))
                    .unwrap_or(out.scale_factor.max(1) as f32);
                OutputSummary {
                    id: out.id,
                    name: out.name,
                    logical_size: (out.logical_w, out.logical_h),
                    physical_size: (out.physical_w, out.physical_h),
                    scale_factor: scale,
                }
            })
            .collect()
    }

    /// Drains and resets the accumulated Wayland event summary.
    pub fn take_pending_events(&mut self) -> WaylandEvents {
        std::mem::take(&mut self.pending_events)
    }

    /// Flushes queued Wayland protocol requests to the compositor.
    pub fn flush(&self) {
        let _ = self.conn.flush();
    }

    /// Tears down all surfaces and GPU resources in strict reverse ownership order
    /// before closing the Wayland display connection.
    pub fn shutdown(&mut self) {
        // 1. Drop every GpuSurface strictly before its LayerSurface / wl_surface.
        for ms in self.surfaces.values_mut() {
            ms.drop_gpu_surface();
        }
        // 2. Destroy SHM swapchains, viewports, fractional scales, and layer surfaces.
        self.surfaces.clear();
        // 3. Drop shared wgpu Device/Queue/Adapter/Instance before closing display.
        self.gpu_ctx = None;
        // 4. Flush destroy requests to compositor.
        let _ = self.conn.flush();
    }

    fn apply_blur_if_changed(&mut self, glass_blur: bool) {
        if !self.apply_hyprland_rules {
            return;
        }
        if self.last_blur_state == Some(glass_blur) {
            return;
        }
        if hyprland::apply_blur_rule(&self.namespace, glass_blur) {
            self.last_blur_state = Some(glass_blur);
        }
    }

    fn release_all_gpu_resources(&mut self) {
        for ms in self.surfaces.values_mut() {
            ms.drop_gpu_surface();
        }
        self.gpu_ctx = None;
    }

    fn trigger_software_fallback(&mut self) {
        if !self.gpu_failed {
            eprintln!("GPU rendering unavailable; falling back to software tiny-skia renderer.");
        }
        self.gpu_failed = true;
        self.release_all_gpu_resources();
    }

    fn create_managed_surface(&self, out: &TrackedOutput, layout: LayerLayout) -> ManagedSurface {
        let wl_surface = self.compositor_state.create_surface(&self.qh);

        // Full click-through: attach an empty input region and destroy the temporary object.
        let empty_region = self
            .compositor_state
            .wl_compositor()
            .create_region(&self.qh, EmptyRegionTag);
        wl_surface.set_input_region(Some(&empty_region));
        empty_region.destroy();

        let viewport = self
            .viewporter
            .as_ref()
            .map(|vp| vp.get_viewport(&wl_surface, &self.qh, ViewportTag));

        let surface_id = wl_surface.id();
        let fractional_scale_obj = self
            .fractional_scale_mgr
            .as_ref()
            .map(|mgr| mgr.get_fractional_scale(&wl_surface, &self.qh, surface_id.clone()));

        let layer_surface = self.layer_shell.create_layer_surface(
            &self.qh,
            wl_surface,
            layout.layer,
            Some(self.namespace.clone()),
            Some(&out.wl_output),
        );
        layer_surface.set_exclusive_zone(-1);
        layer_surface.set_keyboard_interactivity(KeyboardInteractivity::None);
        apply_layout_to_layer(&layer_surface, layout);
        layer_surface.commit();

        ManagedSurface {
            gpu_surface: None,
            shm_swapchain: None,
            fractional_scale_obj,
            viewport,
            layer_surface,
            surface_id,
            connector_name: out.name.clone(),
            logical_x: out.logical_x,
            logical_y: out.logical_y,
            monitor_logical_w: out.logical_w,
            monitor_logical_h: out.logical_h,
            logical_w: out.logical_w,
            logical_h: if layout.requested_size.1 > 0 {
                layout.requested_size.1
            } else {
                out.logical_h
            },
            integer_scale: out.scale_factor.max(1),
            fractional_scale_120: None,
            applied_layout: layout,
            configured: false,
            closed: false,
            frame_pending: false,
            shm_waiting_for_release: false,
            rendered_idle_clear: false,
            needs_viewport_update: true,
            last_render_time: None,
        }
    }

    fn ensure_gpu_surface_for(&mut self, output_id: u32, dims: SurfaceDimensions) -> bool {
        if self
            .surfaces
            .get(&output_id)
            .is_some_and(|ms| ms.gpu_surface.is_some())
        {
            return true;
        }

        let Some(handles) = self.raw_handles_for(output_id) else {
            self.trigger_software_fallback();
            return false;
        };

        if let Some(ref mut ctx) = self.gpu_ctx {
            // SAFETY: `ManagedSurface` drops `gpu_surface` strictly before `layer_surface`
            // and `WaylandManager` drops all surfaces before `conn`.
            match unsafe { ctx.create_surface(handles, dims) } {
                Ok(gpu_surface) => {
                    if let Some(ms) = self.surfaces.get_mut(&output_id) {
                        ms.shm_swapchain = None;
                        ms.gpu_surface = Some(gpu_surface);
                        return true;
                    }
                    return false;
                }
                Err(err) => {
                    eprintln!("GPU surface creation failed on output {output_id}: {err}");
                    self.trigger_software_fallback();
                    return false;
                }
            }
        }

        // First surface initializes the shared GpuContext (Vulkan -> Wayland EGL).
        // SAFETY: Same lifetime invariant enforced by `ManagedSurface` and `WaylandManager`.
        match unsafe { GpuContext::new_with_surface(handles, dims) } {
            Ok((ctx, gpu_surface)) => {
                eprintln!(
                    "GPU renderer initialized: {} ({})",
                    ctx.kind().as_str(),
                    ctx.adapter_name()
                );
                self.gpu_ctx = Some(ctx);
                if let Some(ms) = self.surfaces.get_mut(&output_id) {
                    ms.shm_swapchain = None;
                    ms.gpu_surface = Some(gpu_surface);
                    true
                } else {
                    false
                }
            }
            Err(err) => {
                eprintln!("GPU initialization failed ({err}); using software renderer.");
                self.trigger_software_fallback();
                false
            }
        }
    }

    fn render_surface_gpu(
        &mut self,
        output_id: u32,
        config: &Config,
        colors: &Colors,
        frame: Option<&DspFrame<'_>>,
        dims: SurfaceDimensions,
        ripples: &[[f32; 4]; MAX_RIPPLES],
    ) -> (RenderOutcome, bool) {
        let Some(ms) = self.surfaces.get_mut(&output_id) else {
            return (RenderOutcome::Presented, false);
        };
        let Some(ref mut ctx) = self.gpu_ctx else {
            return (RenderOutcome::FallbackToSoftware, false);
        };
        let ManagedSurface {
            gpu_surface: Some(gpu_surface),
            viewport,
            layer_surface,
            logical_w,
            logical_h,
            integer_scale,
            frame_pending,
            needs_viewport_update,
            ..
        } = ms
        else {
            return (RenderOutcome::FallbackToSoftware, false);
        };

        let qh = &self.qh;
        let mut committed = false;
        let outcome = ctx.render_surface(gpu_surface, config, colors, frame, dims, ripples, || {
            let wl_surface = layer_surface.wl_surface();
            sync_viewport_and_scale_fields(
                wl_surface,
                viewport.as_ref(),
                *logical_w,
                *logical_h,
                *integer_scale,
                needs_viewport_update,
            );
            wl_surface.frame(qh, wl_surface.clone());
            *frame_pending = true;
            committed = true;
        });

        (outcome, committed)
    }

    fn render_surface_shm(
        &mut self,
        output_id: u32,
        config: &Config,
        colors: &Colors,
        frame: Option<&DspFrame<'_>>,
        dims: SurfaceDimensions,
        ripples: &[[f32; 4]; MAX_RIPPLES],
    ) -> bool {
        let needs_pool = self.surfaces.get(&output_id).is_some_and(|ms| {
            ms.shm_swapchain
                .as_ref()
                .is_none_or(|sw| !sw.matches_size(dims.physical_w, dims.physical_h))
        });

        if needs_pool {
            self.shm_generation = self.shm_generation.wrapping_add(1);
            let generation = self.shm_generation;
            match ShmSwapchain::new(
                self.shm_state.wl_shm(),
                &self.qh,
                output_id,
                generation,
                dims.physical_w,
                dims.physical_h,
            ) {
                Ok(swapchain) => {
                    if let Some(ms) = self.surfaces.get_mut(&output_id) {
                        ms.shm_swapchain = Some(swapchain);
                    }
                }
                Err(err) => {
                    eprintln!("SHM swapchain allocation failed for output {output_id}: {err}");
                    return false;
                }
            }
        }

        let Some(ms) = self.surfaces.get_mut(&output_id) else {
            return false;
        };
        let slot_idx = {
            let Some(ref mut swapchain) = ms.shm_swapchain else {
                return false;
            };
            let Some((slot_idx, bgra_slice)) = swapchain.acquire_free_slot() else {
                // All triple-buffered SHM slots are held by compositor; wake on wl_buffer::Release.
                ms.shm_waiting_for_release = true;
                return false;
            };
            ms.shm_waiting_for_release = false;

            if let Err(err) = self
                .sw_renderer
                .render_to_bgra(config, colors, frame, dims, ripples, bgra_slice)
            {
                eprintln!("Software render failed on output {output_id}: {err}");
                return false;
            }
            slot_idx
        };

        ms.sync_viewport_and_scale();
        let wl_surface = ms.layer_surface.wl_surface();
        let Some(ref mut swapchain) = ms.shm_swapchain else {
            return false;
        };
        swapchain.commit_slot(slot_idx, wl_surface);
        wl_surface.frame(&self.qh, wl_surface.clone());
        ms.frame_pending = true;
        wl_surface.commit();
        true
    }

    fn raw_handles_for(&self, output_id: u32) -> Option<WaylandRawHandles> {
        let ms = self.surfaces.get(&output_id)?;
        let display_ptr = self.conn.backend().display_ptr().cast::<c_void>();
        let surface_ptr = ms.layer_surface.wl_surface().id().as_ptr().cast::<c_void>();
        WaylandRawHandles::from_ptrs(display_ptr, surface_ptr)
    }

    fn surface_by_wl_id_mut(&mut self, id: &ObjectId) -> Option<&mut ManagedSurface> {
        self.surfaces.values_mut().find(|ms| &ms.surface_id == id)
    }

    fn collect_tracked_outputs(&self) -> Vec<TrackedOutput> {
        let mut outputs = Vec::new();
        for wl_out in self.output_state.outputs() {
            let Some(info) = self.output_state.info(&wl_out) else {
                continue;
            };
            let Some((logical_w, logical_h, physical_w, physical_h)) =
                resolve_output_dimensions(&info)
            else {
                continue;
            };
            let name = info
                .name
                .clone()
                .filter(|s| !s.is_empty())
                .unwrap_or_else(|| format!("wl-output-{}", info.id));
            let (logical_x, logical_y) = info.logical_position.unwrap_or(info.location);
            outputs.push(TrackedOutput {
                id: info.id,
                name,
                logical_x,
                logical_y,
                logical_w,
                logical_h,
                physical_w,
                physical_h,
                scale_factor: info.scale_factor.max(1),
                wl_output: wl_out,
            });
        }
        outputs.sort_by_key(|o| o.id);
        outputs
    }
}

impl Drop for WaylandManager {
    fn drop(&mut self) {
        self.shutdown();
    }
}

fn apply_layout_to_layer(layer_surface: &LayerSurface, layout: LayerLayout) {
    layer_surface.set_layer(layout.layer);
    layer_surface.set_anchor(layout.anchor);
    layer_surface.set_margin(
        layout.margins.0,
        layout.margins.1,
        layout.margins.2,
        layout.margins.3,
    );
    layer_surface.set_size(layout.requested_size.0, layout.requested_size.1);
}

fn layer_mode_to_wlr(mode: LayerMode) -> Layer {
    match mode {
        LayerMode::Background => Layer::Background,
        LayerMode::Bottom => Layer::Bottom,
        LayerMode::Top => Layer::Top,
        LayerMode::Overlay => Layer::Overlay,
    }
}

/// Computes `zwlr_layer_surface_v1` layer, anchor flags, margins, and requested size.
///
/// Follows the `wlr-layer-shell` protocol invariant: dual-anchored axes pass `0` in `set_size`
/// so the compositor derives exact dimensions from the output geometry minus margins.
fn compute_layer_layout(
    config: &Config,
    layer_mode: LayerMode,
    monitor_w: u32,
    monitor_h: u32,
) -> LayerLayout {
    let layer = layer_mode_to_wlr(layer_mode);
    let mon_w = monitor_w.max(1);
    let mon_h = monitor_h.max(1);
    let (win_h, content_height, top_margin) = config.surface_vertical_geometry(mon_w, mon_h);

    if config.style.is_fullscreen() {
        return LayerLayout {
            layer,
            anchor: Anchor::LEFT | Anchor::RIGHT | Anchor::TOP | Anchor::BOTTOM,
            margins: (0, 0, 0, 0),
            requested_size: (0, 0),
            content_height,
        };
    }

    match config.position {
        Position::Top => LayerLayout {
            layer,
            anchor: Anchor::LEFT | Anchor::RIGHT | Anchor::TOP,
            margins: (0, 0, 0, 0),
            requested_size: (0, win_h),
            content_height,
        },
        Position::Bottom => LayerLayout {
            layer,
            anchor: Anchor::LEFT | Anchor::RIGHT | Anchor::BOTTOM,
            margins: (0, 0, 0, 0),
            requested_size: (0, win_h),
            content_height,
        },
        Position::Center => {
            let total_margin = mon_h.saturating_sub(win_h);
            let top = (top_margin.max(0) as u32).min(total_margin);
            let bottom = total_margin.saturating_sub(top);
            LayerLayout {
                layer,
                anchor: Anchor::LEFT | Anchor::RIGHT | Anchor::TOP | Anchor::BOTTOM,
                margins: (top as i32, 0, bottom as i32, 0),
                requested_size: (0, 0),
                content_height,
            }
        }
    }
}

/// Extracts logical and physical output dimensions from SCTK `OutputInfo`.
fn resolve_output_dimensions(info: &OutputInfo) -> Option<(u32, u32, u32, u32)> {
    let scale = info.scale_factor.max(1) as u32;
    let rotated = matches!(
        info.transform,
        wl_output::Transform::_90
            | wl_output::Transform::_270
            | wl_output::Transform::Flipped90
            | wl_output::Transform::Flipped270
    );

    let mode_phys = info
        .modes
        .iter()
        .find(|m| m.current)
        .or_else(|| info.modes.first())
        .and_then(|m| {
            let (mw, mh) = m.dimensions;
            if mw > 0 && mh > 0 {
                let (pw, ph) = if rotated {
                    (mh as u32, mw as u32)
                } else {
                    (mw as u32, mh as u32)
                };
                Some((pw, ph))
            } else {
                None
            }
        });

    let logical = info
        .logical_size
        .and_then(|(w, h)| (w > 0 && h > 0).then_some((w as u32, h as u32)))
        .or_else(|| {
            mode_phys.map(|(pw, ph)| (pw.div_ceil(scale).max(1), ph.div_ceil(scale).max(1)))
        })?;

    let physical = mode_phys.unwrap_or((logical.0 * scale, logical.1 * scale));
    Some((logical.0, logical.1, physical.0, physical.1))
}

/// Selects matching output IDs according to [`MonitorMode`] and optional Hyprland focus.
fn select_target_output_ids(
    outputs: &[TrackedOutput],
    mode: &MonitorMode,
    focused_name: Option<&str>,
    enabled: bool,
) -> Vec<u32> {
    if !enabled || outputs.is_empty() {
        return Vec::new();
    }
    match mode {
        MonitorMode::All => outputs.iter().map(|o| o.id).collect(),
        MonitorMode::Named(target) => outputs
            .iter()
            .filter(|o| o.name == *target)
            .map(|o| o.id)
            .collect(),
        MonitorMode::Primary => {
            if let Some(focused) = focused_name
                && let Some(found) = outputs.iter().find(|o| o.name == focused)
            {
                return vec![found.id];
            }
            vec![outputs[0].id]
        }
    }
}

// -----------------------------------------------------------------------------
// SCTK & Wayland Protocol Handlers
// -----------------------------------------------------------------------------

impl ProvidesRegistryState for WaylandManager {
    fn registry(&mut self) -> &mut RegistryState {
        &mut self.registry_state
    }

    registry_handlers![OutputState];
}

impl OutputHandler for WaylandManager {
    fn output_state(&mut self) -> &mut OutputState {
        &mut self.output_state
    }

    fn new_output(
        &mut self,
        _conn: &Connection,
        _qh: &QueueHandle<Self>,
        _output: wl_output::WlOutput,
    ) {
        self.pending_events.outputs_changed = true;
    }

    fn update_output(
        &mut self,
        _conn: &Connection,
        _qh: &QueueHandle<Self>,
        _output: wl_output::WlOutput,
    ) {
        self.pending_events.outputs_changed = true;
    }

    fn output_destroyed(
        &mut self,
        _conn: &Connection,
        _qh: &QueueHandle<Self>,
        _output: wl_output::WlOutput,
    ) {
        self.pending_events.outputs_changed = true;
    }
}

impl CompositorHandler for WaylandManager {
    fn scale_factor_changed(
        &mut self,
        _conn: &Connection,
        _qh: &QueueHandle<Self>,
        surface: &wl_surface::WlSurface,
        new_factor: i32,
    ) {
        let id = surface.id();
        if let Some(ms) = self.surface_by_wl_id_mut(&id) {
            let clamped = new_factor.max(1);
            if ms.integer_scale != clamped {
                ms.integer_scale = clamped;
                ms.needs_viewport_update = true;
                ms.rendered_idle_clear = false;
                self.pending_events.surfaces_configured = true;
            }
        }
    }

    fn transform_changed(
        &mut self,
        _conn: &Connection,
        _qh: &QueueHandle<Self>,
        _surface: &wl_surface::WlSurface,
        _new_transform: wl_output::Transform,
    ) {
    }

    fn frame(
        &mut self,
        _conn: &Connection,
        _qh: &QueueHandle<Self>,
        surface: &wl_surface::WlSurface,
        _time: u32,
    ) {
        let id = surface.id();
        if let Some(ms) = self.surface_by_wl_id_mut(&id) {
            ms.frame_pending = false;
            self.pending_events.frame_done = true;
        }
    }

    fn surface_enter(
        &mut self,
        _conn: &Connection,
        _qh: &QueueHandle<Self>,
        _surface: &wl_surface::WlSurface,
        _output: &wl_output::WlOutput,
    ) {
    }

    fn surface_leave(
        &mut self,
        _conn: &Connection,
        _qh: &QueueHandle<Self>,
        _surface: &wl_surface::WlSurface,
        _output: &wl_output::WlOutput,
    ) {
    }
}

impl LayerShellHandler for WaylandManager {
    fn closed(&mut self, _conn: &Connection, _qh: &QueueHandle<Self>, layer: &LayerSurface) {
        let id = layer.wl_surface().id();
        if let Some(ms) = self.surface_by_wl_id_mut(&id) {
            ms.closed = true;
            self.pending_events.surface_closed = true;
        }
    }

    fn configure(
        &mut self,
        _conn: &Connection,
        _qh: &QueueHandle<Self>,
        layer: &LayerSurface,
        configure: LayerSurfaceConfigure,
        _serial: u32,
    ) {
        let id = layer.wl_surface().id();
        if let Some(ms) = self.surface_by_wl_id_mut(&id) {
            if configure.new_size.0 > 0 {
                ms.logical_w = configure.new_size.0;
            }
            if configure.new_size.1 > 0 {
                ms.logical_h = configure.new_size.1;
            }
            ms.configured = true;
            ms.needs_viewport_update = true;
            ms.rendered_idle_clear = false;
            self.pending_events.surfaces_configured = true;
        }
    }
}

impl ShmHandler for WaylandManager {
    fn shm_state(&mut self) -> &mut Shm {
        &mut self.shm_state
    }
}

impl Dispatch<wl_region::WlRegion, EmptyRegionTag> for WaylandManager {
    fn event(
        _state: &mut Self,
        _proxy: &wl_region::WlRegion,
        _event: wl_region::Event,
        _data: &EmptyRegionTag,
        _conn: &Connection,
        _qh: &QueueHandle<Self>,
    ) {
    }
}

impl Dispatch<wl_shm_pool::WlShmPool, ShmPoolTag> for WaylandManager {
    fn event(
        _state: &mut Self,
        _proxy: &wl_shm_pool::WlShmPool,
        _event: wl_shm_pool::Event,
        _data: &ShmPoolTag,
        _conn: &Connection,
        _qh: &QueueHandle<Self>,
    ) {
    }
}

impl Dispatch<wl_buffer::WlBuffer, ShmBufferTag> for WaylandManager {
    fn event(
        state: &mut Self,
        _proxy: &wl_buffer::WlBuffer,
        event: wl_buffer::Event,
        tag: &ShmBufferTag,
        _conn: &Connection,
        _qh: &QueueHandle<Self>,
    ) {
        if let wl_buffer::Event::Release = event
            && let Some(ms) = state.surfaces.get_mut(&tag.output_id)
            && let Some(ref mut swapchain) = ms.shm_swapchain
        {
            swapchain.mark_released(tag.generation, tag.slot_index);
            if ms.shm_waiting_for_release {
                ms.shm_waiting_for_release = false;
                state.pending_events.frame_done = true;
            }
        }
    }
}

impl Dispatch<wp_viewporter::WpViewporter, ViewporterTag> for WaylandManager {
    fn event(
        _state: &mut Self,
        _proxy: &wp_viewporter::WpViewporter,
        _event: wp_viewporter::Event,
        _data: &ViewporterTag,
        _conn: &Connection,
        _qh: &QueueHandle<Self>,
    ) {
    }
}

impl Dispatch<wp_viewport::WpViewport, ViewportTag> for WaylandManager {
    fn event(
        _state: &mut Self,
        _proxy: &wp_viewport::WpViewport,
        _event: wp_viewport::Event,
        _data: &ViewportTag,
        _conn: &Connection,
        _qh: &QueueHandle<Self>,
    ) {
    }
}

impl Dispatch<wp_fractional_scale_manager_v1::WpFractionalScaleManagerV1, FractionalScaleMgrTag>
    for WaylandManager
{
    fn event(
        _state: &mut Self,
        _proxy: &wp_fractional_scale_manager_v1::WpFractionalScaleManagerV1,
        _event: wp_fractional_scale_manager_v1::Event,
        _data: &FractionalScaleMgrTag,
        _conn: &Connection,
        _qh: &QueueHandle<Self>,
    ) {
    }
}

impl Dispatch<wp_fractional_scale_v1::WpFractionalScaleV1, ObjectId> for WaylandManager {
    fn event(
        state: &mut Self,
        _proxy: &wp_fractional_scale_v1::WpFractionalScaleV1,
        event: wp_fractional_scale_v1::Event,
        surface_id: &ObjectId,
        _conn: &Connection,
        _qh: &QueueHandle<Self>,
    ) {
        if let wp_fractional_scale_v1::Event::PreferredScale { scale } = event
            && scale > 0
            && let Some(ms) = state.surface_by_wl_id_mut(surface_id)
            && ms.fractional_scale_120 != Some(scale)
        {
            ms.fractional_scale_120 = Some(scale);
            ms.needs_viewport_update = true;
            ms.rendered_idle_clear = false;
            state.pending_events.surfaces_configured = true;
        }
    }
}

impl Dispatch<zwp_linux_dmabuf_v1::ZwpLinuxDmabufV1, DmabufTag> for WaylandManager {
    fn event(
        _state: &mut Self,
        _proxy: &zwp_linux_dmabuf_v1::ZwpLinuxDmabufV1,
        _event: zwp_linux_dmabuf_v1::Event,
        _data: &DmabufTag,
        _conn: &Connection,
        _qh: &QueueHandle<Self>,
    ) {
    }
}

impl Dispatch<zwp_linux_dmabuf_feedback_v1::ZwpLinuxDmabufFeedbackV1, DmabufFeedbackTag>
    for WaylandManager
{
    fn event(
        state: &mut Self,
        _proxy: &zwp_linux_dmabuf_feedback_v1::ZwpLinuxDmabufFeedbackV1,
        event: zwp_linux_dmabuf_feedback_v1::Event,
        _data: &DmabufFeedbackTag,
        _conn: &Connection,
        _qh: &QueueHandle<Self>,
    ) {
        match event {
            zwp_linux_dmabuf_feedback_v1::Event::MainDevice { device } => {
                state.dmabuf_main_device = decode_dmabuf_dev_t(&device);
            }
            zwp_linux_dmabuf_feedback_v1::Event::FormatTable { fd, .. } => {
                drop(fd);
            }
            _ => {}
        }
    }
}

fn decode_dmabuf_dev_t(bytes: &[u8]) -> Option<libc::dev_t> {
    if bytes.len() == 8 {
        let raw: [u8; 8] = bytes.try_into().ok()?;
        return Some(u64::from_ne_bytes(raw) as libc::dev_t);
    }
    if bytes.len() == 4 {
        let raw: [u8; 4] = bytes.try_into().ok()?;
        return Some(u32::from_ne_bytes(raw) as libc::dev_t);
    }
    None
}

delegate_registry!(WaylandManager);
delegate_output!(WaylandManager);
delegate_compositor!(WaylandManager);
delegate_shm!(WaylandManager);
delegate_layer!(WaylandManager);

#[cfg(test)]
#[allow(clippy::field_reassign_with_default)]
mod tests {
    use super::*;
    use crate::config::Style;

    #[test]
    fn layer_layout_anchors_margins_and_sizes_match_wlr_layer_shell_rules() {
        let mut cfg = Config::default();
        cfg.style = Style::Bars;
        cfg.height_pct = 0.5;
        cfg.bars = 72;

        // Top linear strip: LEFT|RIGHT|TOP, height > 0, width = 0.
        cfg.position = Position::Top;
        let top = compute_layer_layout(&cfg, LayerMode::Bottom, 1920, 1080);
        assert_eq!(top.layer, Layer::Bottom);
        assert_eq!(top.anchor, Anchor::LEFT | Anchor::RIGHT | Anchor::TOP);
        assert_eq!(top.margins, (0, 0, 0, 0));
        assert_eq!(top.requested_size, (0, 572));

        // Bottom linear strip with Top layer active: Layer::Top.
        cfg.position = Position::Bottom;
        let bot = compute_layer_layout(&cfg, LayerMode::Top, 1920, 1080);
        assert_eq!(bot.layer, Layer::Top);
        assert_eq!(bot.anchor, Anchor::LEFT | Anchor::RIGHT | Anchor::BOTTOM);
        assert_eq!(bot.margins, (0, 0, 0, 0));
        assert_eq!(bot.requested_size, (0, 572));

        // Background and Overlay layers map directly to their zwlr_layer_shell_v1 planes.
        let bg = compute_layer_layout(&cfg, LayerMode::Background, 1920, 1080);
        assert_eq!(bg.layer, Layer::Background);
        let ov = compute_layer_layout(&cfg, LayerMode::Overlay, 1920, 1080);
        assert_eq!(ov.layer, Layer::Overlay);

        // Center linear strip: anchors all 4 edges with symmetric margins and set_size(0, 0).
        cfg.position = Position::Center;
        let ctr = compute_layer_layout(&cfg, LayerMode::Bottom, 1920, 1081);
        assert_eq!(
            ctr.anchor,
            Anchor::LEFT | Anchor::RIGHT | Anchor::TOP | Anchor::BOTTOM
        );
        assert_eq!(ctr.requested_size, (0, 0));
        // Odd monitor height: top + bottom + win_h must reconstruct exact monitor height.
        let (expected_win_h, _, _) = cfg.surface_vertical_geometry(1920, 1081);
        assert_eq!(
            ctr.margins.0 as u32 + ctr.margins.2 as u32 + expected_win_h,
            1081
        );

        // Fullscreen style spans full output regardless of position.
        cfg.style = Style::Circle;
        cfg.position = Position::Bottom;
        let full = compute_layer_layout(&cfg, LayerMode::Overlay, 2560, 1440);
        assert_eq!(full.layer, Layer::Overlay);
        assert_eq!(
            full.anchor,
            Anchor::LEFT | Anchor::RIGHT | Anchor::TOP | Anchor::BOTTOM
        );
        assert_eq!(full.margins, (0, 0, 0, 0));
        assert_eq!(full.requested_size, (0, 0));
    }

    #[test]
    fn monitor_mode_selection_handles_primary_all_named_disabled_and_empty() {
        // Test selection logic without needing live Wayland protocol proxies.
        fn select(
            items: &[(u32, &str)],
            mode: &MonitorMode,
            focused: Option<&str>,
            enabled: bool,
        ) -> Vec<u32> {
            if !enabled || items.is_empty() {
                return Vec::new();
            }
            match mode {
                MonitorMode::All => items.iter().map(|(id, _)| *id).collect(),
                MonitorMode::Named(target) => items
                    .iter()
                    .filter(|(_, name)| *name == target.as_str())
                    .map(|(id, _)| *id)
                    .collect(),
                MonitorMode::Primary => {
                    if let Some(f) = focused
                        && let Some((id, _)) = items.iter().find(|(_, name)| *name == f)
                    {
                        return vec![*id];
                    }
                    vec![items[0].0]
                }
            }
        }

        let outs = [(10, "eDP-1"), (20, "DP-1"), (30, "HDMI-A-1")];
        assert_eq!(
            select(&outs, &MonitorMode::Primary, Some("DP-1"), true),
            vec![20]
        );
        assert_eq!(
            select(&outs, &MonitorMode::Primary, Some("DP-9"), true),
            vec![10]
        );
        assert_eq!(select(&outs, &MonitorMode::Primary, None, true), vec![10]);
        assert_eq!(
            select(&outs, &MonitorMode::All, Some("DP-1"), true),
            vec![10, 20, 30]
        );
        assert_eq!(
            select(&outs, &MonitorMode::Named("HDMI-A-1".into()), None, true),
            vec![30]
        );
        assert_eq!(
            select(&outs, &MonitorMode::Named("MISSING".into()), None, true),
            Vec::<u32>::new()
        );
        assert_eq!(
            select(&outs, &MonitorMode::All, None, false),
            Vec::<u32>::new()
        );
        assert_eq!(
            select(&[], &MonitorMode::Primary, Some("DP-1"), true),
            Vec::<u32>::new()
        );
    }

    #[test]
    fn wayland_events_any_tracks_flags() {
        assert!(!WaylandEvents::default().any());
        assert!(
            WaylandEvents {
                outputs_changed: true,
                ..Default::default()
            }
            .any()
        );
        assert!(
            WaylandEvents {
                surfaces_configured: true,
                ..Default::default()
            }
            .any()
        );
        assert!(
            WaylandEvents {
                frame_done: true,
                ..Default::default()
            }
            .any()
        );
        assert!(
            WaylandEvents {
                surface_closed: true,
                ..Default::default()
            }
            .any()
        );
    }
}
