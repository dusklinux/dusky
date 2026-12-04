//! Shared `wgpu` 27 GPU renderer (Vulkan-first, Wayland EGL fallback) with
//! primary-GPU PCI matching, software-driver (`DeviceType::Cpu`) rejection,
//! per-output surfaces, swapchains, and dedicated 2,208-byte uniform buffers.
//!
//! Lifetime invariant: every [`GpuSurface`] borrows raw Wayland `wl_display`
//! and `wl_surface` pointers and MUST be dropped strictly before its Wayland
//! `LayerSurface` / `wl_surface` and before closing the Wayland display.

use crate::config::Config;
use crate::dsp::DspFrame;
use crate::gpu::{self, PrimaryGpu};
use crate::render::{
    MAX_RIPPLES, RenderOutcome, RendererKind, SurfaceDimensions, UNIFORMS_SIZE_BYTES,
    VisualizerUniforms, WGSL_SHADER_SOURCE,
};
use crate::theme::Colors;
use raw_window_handle::{
    RawDisplayHandle, RawWindowHandle, WaylandDisplayHandle, WaylandWindowHandle,
};
use std::borrow::Cow;
use std::collections::HashMap;
use std::env;
use std::ffi::c_void;
use std::ptr::NonNull;
use std::sync::Arc;
use std::sync::atomic::{AtomicBool, Ordering};

/// Maximum consecutive non-fatal swapchain timeouts before escalating to software fallback.
const MAX_CONSECUTIVE_TIMEOUTS: u32 = 5;

/// Raw Wayland display and surface pointers required to construct a `wgpu::Surface`.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct WaylandRawHandles {
    pub display: NonNull<c_void>,
    pub surface: NonNull<c_void>,
}

impl WaylandRawHandles {
    /// Wraps raw Wayland C pointers, returning `None` if either pointer is null.
    pub fn from_ptrs(display: *mut c_void, surface: *mut c_void) -> Option<Self> {
        Some(Self {
            display: NonNull::new(display)?,
            surface: NonNull::new(surface)?,
        })
    }

    fn into_raw_handles(self) -> (RawDisplayHandle, RawWindowHandle) {
        (
            RawDisplayHandle::Wayland(WaylandDisplayHandle::new(self.display)),
            RawWindowHandle::Wayland(WaylandWindowHandle::new(self.surface)),
        )
    }
}

/// Per-output Wayland `wgpu` swapchain and dedicated 2,208-byte uniform binding.
pub struct GpuSurface {
    surface: wgpu::Surface<'static>,
    config: wgpu::SurfaceConfiguration,
    uniform_buffer: wgpu::Buffer,
    bind_group: wgpu::BindGroup,
    premultiply_alpha: bool,
    linearize_srgb: bool,
    needs_reconfigure: bool,
    consecutive_timeouts: u32,
}

impl GpuSurface {
    /// Configured swapchain texture format for this output.
    pub const fn format(&self) -> wgpu::TextureFormat {
        self.config.format
    }

    /// Whether the WGSL shader must premultiply RGB by alpha for this surface's alpha mode.
    pub const fn premultiply_alpha(&self) -> bool {
        self.premultiply_alpha
    }

    /// Whether the WGSL shader must linearize sRGB output for an sRGB-only swapchain format.
    pub const fn linearize_srgb(&self) -> bool {
        self.linearize_srgb
    }

    /// Current configured physical swapchain dimensions `(width, height)`.
    pub const fn physical_size(&self) -> (u32, u32) {
        (self.config.width, self.config.height)
    }
}

/// Shared `wgpu` 27 device, queue, WGSL shader module, and cached per-format render pipelines.
pub struct GpuContext {
    instance: wgpu::Instance,
    adapter: wgpu::Adapter,
    device: wgpu::Device,
    queue: wgpu::Queue,
    shader: wgpu::ShaderModule,
    bind_group_layout: wgpu::BindGroupLayout,
    pipeline_layout: wgpu::PipelineLayout,
    pipelines: HashMap<wgpu::TextureFormat, wgpu::RenderPipeline>,
    kind: RendererKind,
    adapter_name: String,
    faulted: Arc<AtomicBool>,
}

impl GpuContext {
    /// Initializes the shared GPU context together with the first Wayland output surface.
    ///
    /// Selecting the adapter against the first real surface guarantees presentation
    /// compatibility on both Vulkan and Wayland EGL, matches the primary compositor GPU's
    /// PCI identity when known, and rejects slow CPU adapters (`lavapipe`/`llvmpipe`)
    /// unless `WGPU_ADAPTER_NAME` is explicitly set.
    ///
    /// # Safety
    /// `handles.display` and `handles.surface` must be valid Wayland pointers that remain
    /// alive until the returned [`GpuSurface`] is dropped.
    pub unsafe fn new_with_surface(
        handles: WaylandRawHandles,
        dims: SurfaceDimensions,
    ) -> Result<(Self, GpuSurface), String> {
        let env_override = env::var("WGPU_BACKEND").ok();
        let attempts = resolve_backend_attempts(env_override.as_deref());
        let preferred_gpu = gpu::primary_gpu();
        let explicit_adapter_name = env::var_os("WGPU_ADAPTER_NAME")
            .is_some_and(|v| !v.is_empty());
        let power_pref = default_power_preference(preferred_gpu);

        let mut errors = Vec::with_capacity(attempts.len());
        for backends in attempts {
            let instance = wgpu::Instance::new(&wgpu::InstanceDescriptor {
                backends,
                ..Default::default()
            });

            // SAFETY: Caller guarantees `handles` outlive any created surface; on error
            // the surface is dropped before returning.
            let surface = match unsafe { create_raw_surface(&instance, handles) } {
                Ok(surface) => surface,
                Err(err) => {
                    errors.push(format!("{backends:?} surface creation failed: {err}"));
                    continue;
                }
            };

            let adapter = match select_adapter(
                &instance,
                backends,
                Some(&surface),
                power_pref,
                preferred_gpu,
                explicit_adapter_name,
            ) {
                Ok(adapter) => adapter,
                Err(err) => {
                    errors.push(format!("{backends:?} adapter selection failed: {err}"));
                    continue;
                }
            };

            let mut ctx = match Self::from_instance_and_adapter(instance, adapter) {
                Ok(ctx) => ctx,
                Err(err) => {
                    errors.push(format!("{backends:?} device creation failed: {err}"));
                    continue;
                }
            };

            match ctx.finish_surface_setup(surface, dims) {
                Ok(gpu_surface) => return Ok((ctx, gpu_surface)),
                Err(err) => {
                    errors.push(format!("{backends:?} surface configure failed: {err}"));
                }
            }
        }

        Err(errors.join("; "))
    }

    /// Initializes a headless GPU context without a Wayland surface (used for offscreen tests).
    pub fn new_headless(backends: wgpu::Backends) -> Result<Self, String> {
        let preferred_gpu = gpu::primary_gpu();
        let explicit_adapter_name = env::var_os("WGPU_ADAPTER_NAME")
            .is_some_and(|v| !v.is_empty());
        let power_pref = default_power_preference(preferred_gpu);
        let instance = wgpu::Instance::new(&wgpu::InstanceDescriptor {
            backends,
            ..Default::default()
        });
        let adapter = select_adapter(
            &instance,
            backends,
            None,
            power_pref,
            preferred_gpu,
            explicit_adapter_name,
        )?;
        Self::from_instance_and_adapter(instance, adapter)
    }

    fn from_instance_and_adapter(
        instance: wgpu::Instance,
        adapter: wgpu::Adapter,
    ) -> Result<Self, String> {
        let info = adapter.get_info();
        let kind = match info.backend {
            wgpu::Backend::Vulkan => RendererKind::Vulkan,
            _ => RendererKind::Egl,
        };

        // Keep downlevel feature minimums while lifting resolution limits for 4K/ultrawide HiDPI.
        let required_limits = wgpu::Limits::downlevel_defaults().using_resolution(adapter.limits());
        let (device, queue) = pollster::block_on(adapter.request_device(&wgpu::DeviceDescriptor {
            label: Some("dusky_waves_device"),
            required_features: wgpu::Features::empty(),
            required_limits,
            ..Default::default()
        }))
        .map_err(|err| format!("request_device failed: {err}"))?;

        let faulted = Arc::new(AtomicBool::new(false));
        let err_flag = Arc::clone(&faulted);
        device.on_uncaptured_error(Arc::new(move |err| {
            eprintln!("wgpu uncaptured error (switching to software fallback): {err}");
            err_flag.store(true, Ordering::Release);
        }));

        let lost_flag = Arc::clone(&faulted);
        device.set_device_lost_callback(move |reason, message| {
            eprintln!("wgpu device lost ({reason:?}): {message}");
            lost_flag.store(true, Ordering::Release);
        });

        let shader = device.create_shader_module(wgpu::ShaderModuleDescriptor {
            label: Some("dusky_waves_shader"),
            source: wgpu::ShaderSource::Wgsl(Cow::Borrowed(WGSL_SHADER_SOURCE)),
        });

        let bind_group_layout = device.create_bind_group_layout(&wgpu::BindGroupLayoutDescriptor {
            label: Some("dusky_waves_uniform_bgl"),
            entries: &[wgpu::BindGroupLayoutEntry {
                binding: 0,
                visibility: wgpu::ShaderStages::FRAGMENT,
                ty: wgpu::BindingType::Buffer {
                    ty: wgpu::BufferBindingType::Uniform,
                    has_dynamic_offset: false,
                    min_binding_size: wgpu::BufferSize::new(UNIFORMS_SIZE_BYTES as u64),
                },
                count: None,
            }],
        });

        let pipeline_layout = device.create_pipeline_layout(&wgpu::PipelineLayoutDescriptor {
            label: Some("dusky_waves_pipeline_layout"),
            bind_group_layouts: &[&bind_group_layout],
            push_constant_ranges: &[],
        });

        Ok(Self {
            instance,
            adapter,
            device,
            queue,
            shader,
            bind_group_layout,
            pipeline_layout,
            pipelines: HashMap::with_capacity(2),
            kind,
            adapter_name: info.name,
            faulted,
        })
    }

    /// Active graphics backend (`Vulkan` or `Egl`).
    pub const fn kind(&self) -> RendererKind {
        self.kind
    }

    /// Driver-reported GPU adapter name for startup logs and `dusky_waves status`.
    pub fn adapter_name(&self) -> &str {
        &self.adapter_name
    }

    /// Returns `true` if a fatal uncaptured GPU error or device loss has occurred.
    pub fn is_faulted(&self) -> bool {
        self.faulted.load(Ordering::Acquire)
    }

    /// Creates and configures a [`GpuSurface`] for an additional or hotplugged Wayland output.
    ///
    /// # Safety
    /// `handles.display` and `handles.surface` must remain valid until the returned
    /// [`GpuSurface`] is dropped.
    pub unsafe fn create_surface(
        &mut self,
        handles: WaylandRawHandles,
        dims: SurfaceDimensions,
    ) -> Result<GpuSurface, String> {
        if self.is_faulted() {
            return Err("GPU device is faulted".to_string());
        }
        // SAFETY: Propagated from caller contract.
        let surface = unsafe { create_raw_surface(&self.instance, handles)? };
        self.finish_surface_setup(surface, dims)
    }

    fn finish_surface_setup(
        &mut self,
        surface: wgpu::Surface<'static>,
        dims: SurfaceDimensions,
    ) -> Result<GpuSurface, String> {
        let caps = surface.get_capabilities(&self.adapter);
        let (format, is_srgb_fallback) = select_surface_format(&caps.formats)?;
        let linearize_srgb = format.is_srgb();
        if is_srgb_fallback {
            eprintln!(
                "Note: GPU surface only exposes sRGB formats; using {format:?} with shader sRGB linearization."
            );
        }

        let (present_mode, present_fallback) = select_present_mode(&caps.present_modes)?;
        if present_fallback {
            eprintln!(
                "Note: Standard Wayland present modes unavailable on output; using fallback {present_mode:?}."
            );
        }

        let (alpha_mode, premultiply_alpha) = select_alpha_mode(&caps.alpha_modes)?;

        let config = wgpu::SurfaceConfiguration {
            usage: wgpu::TextureUsages::RENDER_ATTACHMENT,
            format,
            width: dims.physical_w.max(1),
            height: dims.physical_h.max(1),
            present_mode,
            desired_maximum_frame_latency: 2,
            alpha_mode,
            view_formats: Vec::new(),
        };

        self.ensure_pipeline(format);
        surface.configure(&self.device, &config);

        let uniform_buffer = self.device.create_buffer(&wgpu::BufferDescriptor {
            label: Some("dusky_waves_uniform_buf"),
            size: UNIFORMS_SIZE_BYTES as u64,
            usage: wgpu::BufferUsages::UNIFORM | wgpu::BufferUsages::COPY_DST,
            mapped_at_creation: false,
        });

        let bind_group = self.device.create_bind_group(&wgpu::BindGroupDescriptor {
            label: Some("dusky_waves_uniform_bg"),
            layout: &self.bind_group_layout,
            entries: &[wgpu::BindGroupEntry {
                binding: 0,
                resource: uniform_buffer.as_entire_binding(),
            }],
        });

        Ok(GpuSurface {
            surface,
            config,
            uniform_buffer,
            bind_group,
            premultiply_alpha,
            linearize_srgb,
            needs_reconfigure: false,
            consecutive_timeouts: 0,
        })
    }

    /// Reconfigures an existing surface swapchain when physical dimensions change or
    /// after a suboptimal/outdated presentation.
    pub fn reconfigure_surface(
        &mut self,
        surface: &mut GpuSurface,
        dims: SurfaceDimensions,
    ) -> Result<(), String> {
        if self.is_faulted() {
            return Err("GPU device is faulted".to_string());
        }
        let target_w = dims.physical_w.max(1);
        let target_h = dims.physical_h.max(1);
        if surface.config.width == target_w
            && surface.config.height == target_h
            && !surface.needs_reconfigure
        {
            return Ok(());
        }
        surface.config.width = target_w;
        surface.config.height = target_h;
        surface.surface.configure(&self.device, &surface.config);
        surface.needs_reconfigure = false;
        Ok(())
    }

    /// Renders either a live spectrum frame (`Some`) or a clean transparent idle clear (`None`)
    /// onto `surface` without blocking the event loop.
    ///
    /// `pre_present` is invoked strictly after swapchain texture acquisition and GPU command
    /// submission succeed, immediately before `output.present()` commits the Wayland surface.
    /// This guarantees Wayland `wl_surface.frame()` callbacks are never orphaned on timeout
    /// or fallback.
    #[allow(clippy::too_many_arguments)]
    pub fn render_surface<F>(
        &mut self,
        surface: &mut GpuSurface,
        config: &Config,
        colors: &Colors,
        frame: Option<&DspFrame<'_>>,
        dims: SurfaceDimensions,
        ripples: &[[f32; 4]; MAX_RIPPLES],
        pre_present: F,
    ) -> RenderOutcome
    where
        F: FnOnce(),
    {
        if self.is_faulted() {
            return RenderOutcome::FallbackToSoftware;
        }
        if dims.physical_w == 0 || dims.physical_h == 0 {
            return RenderOutcome::Presented;
        }

        if let Err(err) = self.reconfigure_surface(surface, dims) {
            eprintln!("GPU reconfigure failed: {err}");
            self.faulted.store(true, Ordering::Release);
            return RenderOutcome::FallbackToSoftware;
        }

        let output = match surface.surface.get_current_texture() {
            Ok(tex) => {
                surface.consecutive_timeouts = 0;
                tex
            }
            Err(wgpu::SurfaceError::Outdated | wgpu::SurfaceError::Lost) => {
                surface.needs_reconfigure = true;
                if self.reconfigure_surface(surface, dims).is_err() {
                    self.faulted.store(true, Ordering::Release);
                    return RenderOutcome::FallbackToSoftware;
                }
                match surface.surface.get_current_texture() {
                    Ok(tex) => {
                        surface.consecutive_timeouts = 0;
                        tex
                    }
                    Err(wgpu::SurfaceError::Timeout) => {
                        return self.record_timeout(surface);
                    }
                    Err(err) => {
                        eprintln!("GPU swapchain acquire failed after reconfigure: {err}");
                        self.faulted.store(true, Ordering::Release);
                        return RenderOutcome::FallbackToSoftware;
                    }
                }
            }
            Err(wgpu::SurfaceError::Timeout) => {
                return self.record_timeout(surface);
            }
            Err(err @ (wgpu::SurfaceError::OutOfMemory | wgpu::SurfaceError::Other)) => {
                eprintln!("Fatal GPU surface error: {err}");
                self.faulted.store(true, Ordering::Release);
                return RenderOutcome::FallbackToSoftware;
            }
        };

        if output.suboptimal {
            surface.needs_reconfigure = true;
        }

        if let Some(dsp_frame) = frame {
            let uniforms = VisualizerUniforms::from_frame(
                config,
                colors,
                dsp_frame,
                dims,
                surface.premultiply_alpha,
                surface.linearize_srgb,
                ripples,
            );
            self.queue
                .write_buffer(&surface.uniform_buffer, 0, bytemuck::bytes_of(&uniforms));
        }

        let view = output
            .texture
            .create_view(&wgpu::TextureViewDescriptor::default());
        let format = surface.config.format;
        self.ensure_pipeline(format);
        let Some(pipeline) = self.pipelines.get(&format) else {
            self.faulted.store(true, Ordering::Release);
            return RenderOutcome::FallbackToSoftware;
        };

        let mut encoder = self
            .device
            .create_command_encoder(&wgpu::CommandEncoderDescriptor {
                label: Some("dusky_waves_encoder"),
            });

        {
            let mut pass = encoder.begin_render_pass(&wgpu::RenderPassDescriptor {
                label: Some("dusky_waves_pass"),
                color_attachments: &[Some(wgpu::RenderPassColorAttachment {
                    view: &view,
                    depth_slice: None,
                    resolve_target: None,
                    ops: wgpu::Operations {
                        load: wgpu::LoadOp::Clear(wgpu::Color::TRANSPARENT),
                        store: wgpu::StoreOp::Store,
                    },
                })],
                ..Default::default()
            });

            if frame.is_some() {
                pass.set_pipeline(pipeline);
                pass.set_bind_group(0, &surface.bind_group, &[]);
                pass.draw(0..3, 0..1);
            }
        }

        self.queue.submit(Some(encoder.finish()));
        pre_present();
        output.present();

        // Drain any asynchronous driver validation or device-loss notifications non-blockingly.
        let _ = self.device.poll(wgpu::PollType::Poll);
        if self.is_faulted() {
            return RenderOutcome::FallbackToSoftware;
        }

        RenderOutcome::Presented
    }

    fn record_timeout(&self, surface: &mut GpuSurface) -> RenderOutcome {
        surface.consecutive_timeouts = surface.consecutive_timeouts.saturating_add(1);
        if surface.consecutive_timeouts >= MAX_CONSECUTIVE_TIMEOUTS {
            eprintln!(
                "GPU swapchain timed out {} consecutive frames; switching to software fallback.",
                surface.consecutive_timeouts
            );
            self.faulted.store(true, Ordering::Release);
            RenderOutcome::FallbackToSoftware
        } else {
            RenderOutcome::Presented
        }
    }

    fn ensure_pipeline(&mut self, format: wgpu::TextureFormat) {
        if self.pipelines.contains_key(&format) {
            return;
        }
        let pipeline = self
            .device
            .create_render_pipeline(&wgpu::RenderPipelineDescriptor {
                label: Some("dusky_waves_pipeline"),
                layout: Some(&self.pipeline_layout),
                vertex: wgpu::VertexState {
                    module: &self.shader,
                    entry_point: Some("vs_main"),
                    compilation_options: wgpu::PipelineCompilationOptions::default(),
                    buffers: &[],
                },
                primitive: wgpu::PrimitiveState {
                    topology: wgpu::PrimitiveTopology::TriangleList,
                    strip_index_format: None,
                    front_face: wgpu::FrontFace::Ccw,
                    cull_mode: None,
                    unclipped_depth: false,
                    polygon_mode: wgpu::PolygonMode::Fill,
                    conservative: false,
                },
                depth_stencil: None,
                multisample: wgpu::MultisampleState::default(),
                fragment: Some(wgpu::FragmentState {
                    module: &self.shader,
                    entry_point: Some("fs_main"),
                    compilation_options: wgpu::PipelineCompilationOptions::default(),
                    targets: &[Some(wgpu::ColorTargetState {
                        format,
                        // Fullscreen triangle writes premultiplied (or straight) RGBA directly
                        // over the transparent clear attachment.
                        blend: None,
                        write_mask: wgpu::ColorWrites::ALL,
                    })],
                }),
                multiview: None,
                cache: None,
            });
        self.pipelines.insert(format, pipeline);
    }
}

fn default_power_preference(preferred_gpu: Option<&PrimaryGpu>) -> wgpu::PowerPreference {
    wgpu::PowerPreference::from_env().unwrap_or_else(|| {
        if preferred_gpu.is_some_and(|g| g.is_discrete_primary) {
            wgpu::PowerPreference::HighPerformance
        } else {
            wgpu::PowerPreference::LowPower
        }
    })
}

fn select_adapter(
    instance: &wgpu::Instance,
    backends: wgpu::Backends,
    surface: Option<&wgpu::Surface<'_>>,
    power_pref: wgpu::PowerPreference,
    preferred_gpu: Option<&PrimaryGpu>,
    explicit_adapter_name: bool,
) -> Result<wgpu::Adapter, String> {
    if !explicit_adapter_name {
        let mut candidates: Vec<wgpu::Adapter> = instance
            .enumerate_adapters(backends)
            .into_iter()
            .filter(|adapter| {
                surface.is_none_or(|surf| adapter.is_surface_supported(surf))
                    && adapter.get_info().device_type != wgpu::DeviceType::Cpu
            })
            .collect();

        if !candidates.is_empty() {
            candidates.sort_by_key(|adapter| {
                let info = adapter.get_info();
                adapter_rank(&info, preferred_gpu, power_pref)
            });
            return Ok(candidates.swap_remove(0));
        }
    }

    // Fallback to request_adapter (honors WGPU_ADAPTER_NAME and Wayland EGL surface hints).
    let adapter = pollster::block_on(instance.request_adapter(&wgpu::RequestAdapterOptions {
        power_preference: power_pref,
        force_fallback_adapter: false,
        compatible_surface: surface,
    }))
    .map_err(|err| format!("request_adapter failed: {err}"))?;

    let info = adapter.get_info();
    if !explicit_adapter_name && info.device_type == wgpu::DeviceType::Cpu {
        return Err(format!(
            "rejecting CPU software GPU adapter '{}' in favor of tiny-skia renderer",
            info.name
        ));
    }

    Ok(adapter)
}

/// Lower tuple values sort first (higher priority).
fn adapter_rank(
    info: &wgpu::AdapterInfo,
    preferred_gpu: Option<&PrimaryGpu>,
    power_pref: wgpu::PowerPreference,
) -> (u8, u8) {
    let pci_tier = if let Some(primary) = preferred_gpu {
        if info.vendor == primary.vendor_id
            && primary.device_id != 0
            && info.device == primary.device_id
        {
            0
        } else if info.vendor == primary.vendor_id {
            1
        } else {
            2
        }
    } else {
        2
    };

    let type_tier = match power_pref {
        wgpu::PowerPreference::HighPerformance => match info.device_type {
            wgpu::DeviceType::DiscreteGpu => 0,
            wgpu::DeviceType::IntegratedGpu => 1,
            wgpu::DeviceType::VirtualGpu => 2,
            wgpu::DeviceType::Other => 3,
            wgpu::DeviceType::Cpu => 4,
        },
        wgpu::PowerPreference::LowPower | wgpu::PowerPreference::None => match info.device_type {
            wgpu::DeviceType::IntegratedGpu => 0,
            wgpu::DeviceType::VirtualGpu => 1,
            wgpu::DeviceType::DiscreteGpu => 2,
            wgpu::DeviceType::Other => 3,
            wgpu::DeviceType::Cpu => 4,
        },
    };

    (pci_tier, type_tier)
}

unsafe fn create_raw_surface(
    instance: &wgpu::Instance,
    handles: WaylandRawHandles,
) -> Result<wgpu::Surface<'static>, String> {
    let (raw_display_handle, raw_window_handle) = handles.into_raw_handles();
    // SAFETY: Caller enforces Wayland display/surface lifetime strictly outlives `Surface`.
    unsafe {
        instance.create_surface_unsafe(wgpu::SurfaceTargetUnsafe::RawHandle {
            raw_display_handle,
            raw_window_handle,
        })
    }
    .map_err(|err| format!("{err}"))
}

/// Resolves ordered `wgpu` backend attempts: honors explicit `WGPU_BACKEND`, otherwise
/// tries Vulkan first and falls back to Wayland EGL (`Backends::GL`).
pub fn resolve_backend_attempts(env_override: Option<&str>) -> Vec<wgpu::Backends> {
    if let Some(raw) = env_override.map(str::trim).filter(|s| !s.is_empty()) {
        let mut selected = wgpu::Backends::empty();
        for token in raw.split([',', ':', ';']) {
            match token.trim().to_ascii_lowercase().as_str() {
                "vulkan" | "vk" => selected |= wgpu::Backends::VULKAN,
                "gl" | "gles" | "egl" | "opengl" => selected |= wgpu::Backends::GL,
                _ => {}
            }
        }
        if !selected.is_empty() {
            return vec![selected];
        }
    }
    vec![wgpu::Backends::VULKAN, wgpu::Backends::GL]
}

/// Selects a linear/non-sRGB 8-bit swapchain format so WGSL sRGB colors avoid double-gamma washout.
/// Returns `(format, used_srgb_fallback)`.
pub fn select_surface_format(
    formats: &[wgpu::TextureFormat],
) -> Result<(wgpu::TextureFormat, bool), String> {
    if formats.is_empty() {
        return Err("Surface reported zero supported texture formats".to_string());
    }
    for preferred in [
        wgpu::TextureFormat::Bgra8Unorm,
        wgpu::TextureFormat::Rgba8Unorm,
    ] {
        if formats.contains(&preferred) {
            return Ok((preferred, false));
        }
    }
    if let Some(&non_srgb) = formats.iter().find(|f| !f.is_srgb()) {
        return Ok((non_srgb, false));
    }
    Ok((formats[0], true))
}

/// Selects non-blocking Wayland presentation first (`Mailbox` -> `Immediate` -> `Fifo` -> `FifoRelaxed`)
/// because the daemon paces frames explicitly via `wl_surface.frame()` callbacks and `Fifo` can block
/// the single-threaded event loop when surfaces are occluded or DPMS-off.
pub fn select_present_mode(
    modes: &[wgpu::PresentMode],
) -> Result<(wgpu::PresentMode, bool), String> {
    if modes.is_empty() {
        return Err("Surface reported zero supported present modes".to_string());
    }
    for preferred in [
        wgpu::PresentMode::Mailbox,
        wgpu::PresentMode::Immediate,
        wgpu::PresentMode::Fifo,
        wgpu::PresentMode::FifoRelaxed,
    ] {
        if modes.contains(&preferred) {
            return Ok((preferred, false));
        }
    }
    Ok((modes[0], true))
}

/// Selects transparent compositing strictly (`PreMultiplied` -> `PostMultiplied`),
/// rejecting opaque-only surfaces so the visualizer never paints a solid black rectangle.
pub fn select_alpha_mode(
    modes: &[wgpu::CompositeAlphaMode],
) -> Result<(wgpu::CompositeAlphaMode, bool), String> {
    if modes.contains(&wgpu::CompositeAlphaMode::PreMultiplied) {
        return Ok((wgpu::CompositeAlphaMode::PreMultiplied, true));
    }
    if modes.contains(&wgpu::CompositeAlphaMode::PostMultiplied) {
        return Ok((wgpu::CompositeAlphaMode::PostMultiplied, false));
    }
    Err(format!(
        "Surface does not support transparent composite alpha (available: {modes:?})"
    ))
}

#[cfg(test)]
#[allow(clippy::field_reassign_with_default)]
mod tests {
    use super::*;
    use crate::config::Style;
    use std::sync::mpsc;
    use std::thread;
    use std::time::{Duration, Instant};

    #[test]
    fn format_selection_prefers_non_srgb_and_avoids_double_gamma() {
        assert_eq!(
            select_surface_format(&[
                wgpu::TextureFormat::Bgra8UnormSrgb,
                wgpu::TextureFormat::Rgba8Unorm,
                wgpu::TextureFormat::Bgra8Unorm,
            ])
            .unwrap(),
            (wgpu::TextureFormat::Bgra8Unorm, false)
        );
        assert_eq!(
            select_surface_format(&[
                wgpu::TextureFormat::Rgba8UnormSrgb,
                wgpu::TextureFormat::Rgba8Unorm,
            ])
            .unwrap(),
            (wgpu::TextureFormat::Rgba8Unorm, false)
        );
        assert_eq!(
            select_surface_format(&[wgpu::TextureFormat::Bgra8UnormSrgb]).unwrap(),
            (wgpu::TextureFormat::Bgra8UnormSrgb, true)
        );
        assert!(select_surface_format(&[]).is_err());
    }

    #[test]
    fn present_mode_selection_prefers_nonblocking_modes_first() {
        assert_eq!(
            select_present_mode(&[
                wgpu::PresentMode::Fifo,
                wgpu::PresentMode::Immediate,
                wgpu::PresentMode::Mailbox,
            ])
            .unwrap(),
            (wgpu::PresentMode::Mailbox, false)
        );
        assert_eq!(
            select_present_mode(&[wgpu::PresentMode::Fifo, wgpu::PresentMode::Immediate]).unwrap(),
            (wgpu::PresentMode::Immediate, false)
        );
        assert_eq!(
            select_present_mode(&[wgpu::PresentMode::Fifo]).unwrap(),
            (wgpu::PresentMode::Fifo, false)
        );
        assert_eq!(
            select_present_mode(&[wgpu::PresentMode::FifoRelaxed]).unwrap(),
            (wgpu::PresentMode::FifoRelaxed, false)
        );
        assert!(select_present_mode(&[]).is_err());
    }

    #[test]
    fn alpha_mode_selection_requires_transparency_and_rejects_opaque_only() {
        assert_eq!(
            select_alpha_mode(&[
                wgpu::CompositeAlphaMode::Opaque,
                wgpu::CompositeAlphaMode::PostMultiplied,
                wgpu::CompositeAlphaMode::PreMultiplied,
            ])
            .unwrap(),
            (wgpu::CompositeAlphaMode::PreMultiplied, true)
        );
        assert_eq!(
            select_alpha_mode(&[
                wgpu::CompositeAlphaMode::Opaque,
                wgpu::CompositeAlphaMode::PostMultiplied,
            ])
            .unwrap(),
            (wgpu::CompositeAlphaMode::PostMultiplied, false)
        );
        assert!(select_alpha_mode(&[wgpu::CompositeAlphaMode::Opaque]).is_err());
        assert!(select_alpha_mode(&[wgpu::CompositeAlphaMode::Auto]).is_err());
        assert!(select_alpha_mode(&[]).is_err());
    }

    #[test]
    fn backend_attempt_order_defaults_to_vulkan_then_egl_and_respects_env() {
        assert_eq!(
            resolve_backend_attempts(None),
            vec![wgpu::Backends::VULKAN, wgpu::Backends::GL]
        );
        assert_eq!(
            resolve_backend_attempts(Some("gl")),
            vec![wgpu::Backends::GL]
        );
        assert_eq!(
            resolve_backend_attempts(Some("vulkan")),
            vec![wgpu::Backends::VULKAN]
        );
        assert_eq!(
            resolve_backend_attempts(Some("unknown")),
            vec![wgpu::Backends::VULKAN, wgpu::Backends::GL]
        );
    }

    #[test]
    fn adapter_ranking_prefers_exact_primary_pci_match() {
        let primary = PrimaryGpu {
            vendor_id: 0x8086,
            device_id: 0x46a6,
            driver: "i915".into(),
            pci_bdf: "0000:00:02.0".into(),
            is_discrete_primary: false,
        };
        let intel = wgpu::AdapterInfo {
            name: "Intel Iris Xe".into(),
            vendor: 0x8086,
            device: 0x46a6,
            device_type: wgpu::DeviceType::IntegratedGpu,
            driver: "intel".into(),
            driver_info: String::new(),
            backend: wgpu::Backend::Vulkan,
        };
        let nvidia = wgpu::AdapterInfo {
            name: "NVIDIA RTX 3050 Ti".into(),
            vendor: 0x10de,
            device: 0x25a0,
            device_type: wgpu::DeviceType::DiscreteGpu,
            driver: "nvidia".into(),
            driver_info: String::new(),
            backend: wgpu::Backend::Vulkan,
        };
        assert!(
            adapter_rank(&intel, Some(&primary), wgpu::PowerPreference::LowPower)
                < adapter_rank(&nvidia, Some(&primary), wgpu::PowerPreference::LowPower)
        );
    }

    fn render_offscreen_rgba(
        ctx: &mut GpuContext,
        config: &Config,
        colors: &Colors,
        frame: Option<&DspFrame<'_>>,
        dims: SurfaceDimensions,
        ripples: &[[f32; 4]; MAX_RIPPLES],
    ) -> Result<Vec<u8>, String> {
        let format = wgpu::TextureFormat::Rgba8Unorm;
        ctx.ensure_pipeline(format);
        let pipeline = ctx
            .pipelines
            .get(&format)
            .ok_or_else(|| "missing offscreen pipeline".to_string())?;

        let texture = ctx.device.create_texture(&wgpu::TextureDescriptor {
            label: Some("dusky_waves_test_target"),
            size: wgpu::Extent3d {
                width: dims.physical_w,
                height: dims.physical_h,
                depth_or_array_layers: 1,
            },
            mip_level_count: 1,
            sample_count: 1,
            dimension: wgpu::TextureDimension::D2,
            format,
            usage: wgpu::TextureUsages::RENDER_ATTACHMENT | wgpu::TextureUsages::COPY_SRC,
            view_formats: &[],
        });
        let view = texture.create_view(&wgpu::TextureViewDescriptor::default());

        let uniform_buffer = ctx.device.create_buffer(&wgpu::BufferDescriptor {
            label: Some("dusky_waves_test_uniforms"),
            size: UNIFORMS_SIZE_BYTES as u64,
            usage: wgpu::BufferUsages::UNIFORM | wgpu::BufferUsages::COPY_DST,
            mapped_at_creation: false,
        });
        let bind_group = ctx.device.create_bind_group(&wgpu::BindGroupDescriptor {
            label: Some("dusky_waves_test_bg"),
            layout: &ctx.bind_group_layout,
            entries: &[wgpu::BindGroupEntry {
                binding: 0,
                resource: uniform_buffer.as_entire_binding(),
            }],
        });

        if let Some(dsp_frame) = frame {
            let uniforms = VisualizerUniforms::from_frame(
                config, colors, dsp_frame, dims, true, false, ripples,
            );
            ctx.queue
                .write_buffer(&uniform_buffer, 0, bytemuck::bytes_of(&uniforms));
        }

        let unpadded_bpr = dims.physical_w * 4;
        let align = wgpu::COPY_BYTES_PER_ROW_ALIGNMENT;
        let padded_bpr = unpadded_bpr.div_ceil(align) * align;
        let readback = ctx.device.create_buffer(&wgpu::BufferDescriptor {
            label: Some("dusky_waves_test_readback"),
            size: u64::from(padded_bpr) * u64::from(dims.physical_h),
            usage: wgpu::BufferUsages::COPY_DST | wgpu::BufferUsages::MAP_READ,
            mapped_at_creation: false,
        });

        let mut encoder = ctx
            .device
            .create_command_encoder(&wgpu::CommandEncoderDescriptor {
                label: Some("dusky_waves_test_encoder"),
            });
        {
            let mut pass = encoder.begin_render_pass(&wgpu::RenderPassDescriptor {
                label: Some("dusky_waves_test_pass"),
                color_attachments: &[Some(wgpu::RenderPassColorAttachment {
                    view: &view,
                    depth_slice: None,
                    resolve_target: None,
                    ops: wgpu::Operations {
                        load: wgpu::LoadOp::Clear(wgpu::Color::TRANSPARENT),
                        store: wgpu::StoreOp::Store,
                    },
                })],
                ..Default::default()
            });
            if frame.is_some() {
                pass.set_pipeline(pipeline);
                pass.set_bind_group(0, &bind_group, &[]);
                pass.draw(0..3, 0..1);
            }
        }

        encoder.copy_texture_to_buffer(
            wgpu::TexelCopyTextureInfo {
                texture: &texture,
                mip_level: 0,
                origin: wgpu::Origin3d::ZERO,
                aspect: wgpu::TextureAspect::All,
            },
            wgpu::TexelCopyBufferInfo {
                buffer: &readback,
                layout: wgpu::TexelCopyBufferLayout {
                    offset: 0,
                    bytes_per_row: Some(padded_bpr),
                    rows_per_image: Some(dims.physical_h),
                },
            },
            wgpu::Extent3d {
                width: dims.physical_w,
                height: dims.physical_h,
                depth_or_array_layers: 1,
            },
        );

        ctx.queue.submit(Some(encoder.finish()));

        let slice = readback.slice(..);
        let (tx, rx) = mpsc::channel();
        slice.map_async(wgpu::MapMode::Read, move |res| {
            let _ = tx.send(res);
        });

        let deadline = Instant::now() + Duration::from_secs(5);
        loop {
            let _ = ctx.device.poll(wgpu::PollType::Poll);
            match rx.try_recv() {
                Ok(Ok(())) => break,
                Ok(Err(err)) => return Err(format!("buffer map failed: {err}")),
                Err(mpsc::TryRecvError::Empty) => {
                    if Instant::now() >= deadline {
                        return Err("timed out waiting for offscreen GPU readback".to_string());
                    }
                    thread::sleep(Duration::from_millis(1));
                }
                Err(mpsc::TryRecvError::Disconnected) => {
                    return Err("GPU readback channel disconnected".to_string());
                }
            }
        }

        let mapped = slice.get_mapped_range();
        let mut pixels = Vec::with_capacity((unpadded_bpr * dims.physical_h) as usize);
        for row in 0..dims.physical_h as usize {
            let start = row * padded_bpr as usize;
            pixels.extend_from_slice(&mapped[start..start + unpadded_bpr as usize]);
        }
        drop(mapped);
        readback.unmap();
        Ok(pixels)
    }

    fn verify_all_19_styles_on_backend(backends: wgpu::Backends, label: &str) {
        let mut ctx = match GpuContext::new_headless(backends) {
            Ok(ctx) => ctx,
            Err(err) => {
                eprintln!("SKIP {label} headless pixel test (no adapter available): {err}");
                return;
            }
        };

        let colors = Colors::default();
        let dims = SurfaceDimensions::new(320, 180, 1.0, 140.0);
        let data: Vec<f32> = (0..72)
            .map(|i| 0.35 + 0.5 * ((i as f32 * 0.25).sin().abs()))
            .collect();
        let peaks: Vec<f32> = data.iter().map(|&v| (v + 0.12).min(1.0)).collect();
        let frame = DspFrame {
            data: &data,
            peaks: &peaks,
            idle_time: 2.5,
            beat_energy: 0.6,
        };
        let empty_ripples = [[0.0_f32; 4]; MAX_RIPPLES];
        let mut active_ripples = [[0.0_f32; 4]; MAX_RIPPLES];
        active_ripples[0] = [0.5, 0.5, 0.35, 0.9];
        active_ripples[1] = [0.3, 0.6, 0.7, 0.75];

        // Idle clear (frame = None) must be 100% transparent zeroed pixels.
        let cfg_clear = Config::default();
        let cleared =
            render_offscreen_rgba(&mut ctx, &cfg_clear, &colors, None, dims, &empty_ripples)
                .unwrap();
        assert!(
            cleared.iter().all(|&b| b == 0),
            "{label}: idle clear produced non-transparent pixels"
        );

        for style in Style::ALL {
            let mut cfg = Config::default();
            cfg.style = style;
            cfg.bars = 72;
            cfg.shape_rounded = true;
            cfg.peak_caps = true;
            let pixels = render_offscreen_rgba(
                &mut ctx,
                &cfg,
                &colors,
                Some(&frame),
                dims,
                &active_ripples,
            )
            .unwrap();
            let mut lit_pixels = 0usize;
            for px in pixels.as_chunks::<4>().0 {
                assert!(
                    px[0] <= px[3] && px[1] <= px[3] && px[2] <= px[3],
                    "{label} style {} emitted illegal premultiplied pixel {px:?}",
                    style.as_str()
                );
                if px[3] > 0 && (px[0] > 0 || px[1] > 0 || px[2] > 0) {
                    lit_pixels += 1;
                }
            }
            assert!(
                lit_pixels > 0,
                "{label} ({}) produced zero visible pixels for style {}",
                ctx.adapter_name(),
                style.as_str()
            );
            assert!(
                !ctx.is_faulted(),
                "{label} reported GPU fault during style {}",
                style.as_str()
            );
        }
    }

    #[test]
    #[ignore = "requires a working Vulkan GPU adapter"]
    fn headless_vulkan_renders_all_19_styles_with_visible_pixels() {
        verify_all_19_styles_on_backend(wgpu::Backends::VULKAN, "vulkan");
    }

    #[test]
    #[ignore = "requires a working Wayland EGL / GLES GPU adapter"]
    fn headless_egl_renders_all_19_styles_with_visible_pixels() {
        verify_all_19_styles_on_backend(wgpu::Backends::GL, "egl");
    }
}
