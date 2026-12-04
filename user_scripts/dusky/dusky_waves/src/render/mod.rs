//! Shared rendering types, WGSL uniform buffer layout (exact 2,208 bytes),
//! fade-alpha parity helpers, and GPU/software backend routing.

pub mod gpu_renderer;
pub mod sw_renderer;

use crate::config::{Config, FadeDirection, MAX_BARS, Position};
use crate::dsp::DspFrame;
use crate::theme::{Colors, RAMP_LEN};
use bytemuck::{Pod, Zeroable};

/// Embedded WGSL shader implementing all 19 visualizer styles and effects.
pub const WGSL_SHADER_SOURCE: &str = include_str!("shader.wgsl");

/// Maximum concurrent water-drop ripples packed into [`VisualizerUniforms`].
pub const MAX_RIPPLES: usize = 16;

/// Exact byte length of [`VisualizerUniforms`] matching WGSL uniform alignment rules.
pub const UNIFORMS_SIZE_BYTES: usize = 2464;

/// Number of `vec4<f32>` slots holding [`MAX_BARS`] (256) packed scalar floats.
pub const PACKED_SPECTRUM_VECS: usize = MAX_BARS / 4;

/// Active graphics backend reported by status IPC and logged on transitions.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum RendererKind {
    Vulkan,
    Egl,
    Software,
}

impl RendererKind {
    /// Human-readable backend identifier exposed in `dusky_waves status`.
    pub const fn as_str(self) -> &'static str {
        match self {
            Self::Vulkan => "wgpu-vulkan",
            Self::Egl => "wgpu-egl",
            Self::Software => "software-tiny-skia",
        }
    }
}

/// Outcome of presenting a single output surface frame.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum RenderOutcome {
    /// Frame was submitted cleanly (or skipped because dimensions were zero or transient timeout).
    Presented,
    /// Unrecoverable GPU error occurred; caller should switch all outputs to software fallback.
    FallbackToSoftware,
}

/// Logical and physical geometry for a single Wayland output surface.
#[derive(Debug, Clone, Copy, PartialEq)]
pub struct SurfaceDimensions {
    pub logical_w: u32,
    pub logical_h: u32,
    pub physical_w: u32,
    pub physical_h: u32,
    pub scale_factor: f32,
    pub content_height: f32,
}

impl SurfaceDimensions {
    /// Builds validated surface dimensions from logical size, floating scale factor, and content height.
    pub fn new(logical_w: u32, logical_h: u32, scale_factor: f32, content_height: f32) -> Self {
        let scale = if scale_factor.is_finite() && scale_factor > 0.0 {
            scale_factor
        } else {
            1.0
        };
        let lw = logical_w.max(1);
        let lh = logical_h.max(1);
        let pw = ((lw as f32) * scale).round().max(1.0) as u32;
        let ph = ((lh as f32) * scale).round().max(1.0) as u32;
        let ch = if content_height.is_finite() && content_height > 0.0 {
            content_height.min(lh as f32)
        } else {
            lh as f32
        };
        Self {
            logical_w: lw,
            logical_h: lh,
            physical_w: pw,
            physical_h: ph,
            scale_factor: scale,
            content_height: ch,
        }
    }

    /// Builds validated surface dimensions using the exact `wp_fractional_scale_v1`
    /// integer rounding formula: `floor((logical * scale_120 + 60) / 120)`.
    pub fn from_fractional_scale_120(
        logical_w: u32,
        logical_h: u32,
        scale_120: u32,
        content_height: f32,
    ) -> Self {
        let s120 = scale_120.max(1);
        let lw = logical_w.max(1);
        let lh = logical_h.max(1);
        let pw = ((u64::from(lw) * u64::from(s120) + 60) / 120).max(1) as u32;
        let ph = ((u64::from(lh) * u64::from(s120) + 60) / 120).max(1) as u32;
        let ch = if content_height.is_finite() && content_height > 0.0 {
            content_height.min(lh as f32)
        } else {
            lh as f32
        };
        Self {
            logical_w: lw,
            logical_h: lh,
            physical_w: pw,
            physical_h: ph,
            scale_factor: s120 as f32 / 120.0,
            content_height: ch,
        }
    }
}

/// Packed bitfield encoding position, fade direction, boolean flags, and ramp length
/// for `VisualizerUniforms.packed_modes`.
pub const fn pack_modes(
    position: Position,
    fade: FadeDirection,
    shape_rounded: bool,
    peak_caps: bool,
    premultiply_alpha: bool,
    linearize_srgb: bool,
    ramp_len: u32,
) -> u32 {
    let pos_bits = position.shader_id() & 0xF;
    let fade_bits = (fade.shader_id() & 0xF) << 4;
    let rounded_bit = if shape_rounded { 1u32 << 8 } else { 0 };
    let peak_bit = if peak_caps { 1u32 << 9 } else { 0 };
    let premul_bit = if premultiply_alpha { 1u32 << 10 } else { 0 };
    let srgb_bit = if linearize_srgb { 1u32 << 11 } else { 0 };
    let ramp_bits = (ramp_len & 0xFF) << 16;
    pos_bits | fade_bits | rounded_bit | peak_bit | premul_bit | srgb_bit | ramp_bits
}

/// GPU uniform buffer uploaded once per output per frame (`2,464` bytes, 16-byte aligned).
#[repr(C)]
#[derive(Debug, Clone, Copy, Pod, Zeroable)]
pub struct VisualizerUniforms {
    pub style_id: u32,
    pub bars: u32,
    pub segments_count: u32,
    pub packed_modes: u32,

    pub thickness: f32,
    pub fade_amount: f32,
    pub bloom: f32,
    pub inner_glow: f32,

    pub specular_shine: f32,
    pub stardust: f32,
    pub idle_time: f32,
    pub scale_factor: f32,

    pub resolution_x: f32,
    pub resolution_y: f32,
    pub content_height: f32,
    pub beat_energy: f32,

    pub ramp: [[f32; 4]; RAMP_LEN],
    pub data: [[f32; 4]; PACKED_SPECTRUM_VECS],
    pub peaks: [[f32; 4]; PACKED_SPECTRUM_VECS],
    pub ripples: [[f32; 4]; MAX_RIPPLES],
}

impl VisualizerUniforms {
    /// Populates a uniform block from the active [`Config`], [`Colors`], [`DspFrame`],
    /// surface geometry, and per-output ripple slots.
    pub fn from_frame(
        config: &Config,
        colors: &Colors,
        frame: &DspFrame<'_>,
        dims: SurfaceDimensions,
        premultiply_alpha: bool,
        linearize_srgb: bool,
        ripples: &[[f32; 4]; MAX_RIPPLES],
    ) -> Self {
        let mut data = [[0.0_f32; 4]; PACKED_SPECTRUM_VECS];
        let mut peaks = [[0.0_f32; 4]; PACKED_SPECTRUM_VECS];
        let count = (config.bars as usize).min(MAX_BARS);

        for i in 0..count {
            let v = frame.data.get(i).copied().unwrap_or(0.0).clamp(0.0, 1.0);
            data[i >> 2][i & 3] = v;
            if config.peak_caps {
                let p = frame.peaks.get(i).copied().unwrap_or(0.0).clamp(0.0, 1.0);
                peaks[i >> 2][i & 3] = p;
            }
        }

        Self {
            style_id: config.style.shader_id(),
            bars: count as u32,
            segments_count: config.segments_count,
            packed_modes: pack_modes(
                config.position,
                config.fade_direction,
                config.shape_rounded,
                config.peak_caps,
                premultiply_alpha,
                linearize_srgb,
                RAMP_LEN as u32,
            ),
            thickness: config.thickness,
            fade_amount: config.fade_amount,
            bloom: config.bloom,
            inner_glow: config.inner_glow,
            specular_shine: config.specular_shine,
            stardust: config.stardust,
            idle_time: frame.idle_time,
            scale_factor: dims.scale_factor,
            resolution_x: dims.logical_w as f32,
            resolution_y: dims.logical_h as f32,
            content_height: dims.content_height,
            beat_energy: frame.beat_energy,
            ramp: *colors.ramp(),
            data,
            peaks,
            ripples: *ripples,
        }
    }
}

/// Computes the exact 3-stop alpha fade curve shared by `shader.wgsl` and `sw_renderer.rs`.
pub fn apply_fade_alpha(
    base_alpha: f32,
    norm_y: f32,
    fade_dir: FadeDirection,
    fade_amount: f32,
) -> f32 {
    let a = base_alpha.clamp(0.0, 1.0);
    let amt = fade_amount.clamp(0.0, 1.0);
    if fade_dir == FadeDirection::Solid || amt <= 0.0 {
        return a;
    }

    let y = norm_y.clamp(0.0, 1.0);
    let faded = a * (1.0 - amt);
    match fade_dir {
        FadeDirection::FadeToBase => {
            if y < 0.45 {
                let t = y / 0.45;
                faded + (a * 0.8 - faded) * t
            } else {
                let t = (y - 0.45) / 0.55;
                a * 0.8 + (a - a * 0.8) * t
            }
        }
        FadeDirection::FadeToTip => {
            if y < 0.55 {
                let t = y / 0.55;
                a + (a * 0.8 - a) * t
            } else {
                let t = (y - 0.55) / 0.45;
                a * 0.8 + (faded - a * 0.8) * t
            }
        }
        FadeDirection::Solid => a,
    }
}

#[cfg(test)]
#[allow(clippy::field_reassign_with_default)]
mod tests {
    use super::*;
    use std::mem::{align_of, offset_of, size_of};

    #[test]
    fn uniforms_layout_matches_wgsl_2464_byte_spec() {
        assert_eq!(size_of::<VisualizerUniforms>(), UNIFORMS_SIZE_BYTES);
        assert_eq!(size_of::<VisualizerUniforms>() % 16, 0);
        assert!(align_of::<VisualizerUniforms>() >= 4);

        assert_eq!(offset_of!(VisualizerUniforms, style_id), 0);
        assert_eq!(offset_of!(VisualizerUniforms, packed_modes), 12);
        assert_eq!(offset_of!(VisualizerUniforms, thickness), 16);
        assert_eq!(offset_of!(VisualizerUniforms, resolution_x), 48);
        assert_eq!(offset_of!(VisualizerUniforms, ramp), 64);
        assert_eq!(offset_of!(VisualizerUniforms, data), 160);
        assert_eq!(offset_of!(VisualizerUniforms, peaks), 1184);
        assert_eq!(offset_of!(VisualizerUniforms, ripples), 2208);
    }

    #[test]
    fn uniforms_packing_and_mode_bits_match_shader_decoding() {
        let mut cfg = Config::default();
        cfg.bars = 20;
        cfg.position = Position::Bottom;
        cfg.fade_direction = FadeDirection::FadeToTip;
        cfg.shape_rounded = true;
        cfg.peak_caps = true;

        let colors = Colors::default();
        let data: Vec<f32> = (0..20).map(|i| i as f32 / 20.0).collect();
        let peaks: Vec<f32> = (0..20).map(|i| (i as f32 / 20.0 + 0.1).min(1.0)).collect();
        let frame = DspFrame {
            data: &data,
            peaks: &peaks,
            idle_time: 12.5,
            beat_energy: 0.42,
        };
        let mut ripples = [[0.0_f32; 4]; MAX_RIPPLES];
        ripples[0] = [0.25, 0.75, 0.4, 0.9];
        let dims = SurfaceDimensions::from_fractional_scale_120(1920, 540, 180, 480.0);
        let u = VisualizerUniforms::from_frame(&cfg, &colors, &frame, dims, true, true, &ripples);

        assert_eq!(u.packed_modes & 0xF, Position::Bottom.shader_id());
        assert_eq!(
            (u.packed_modes >> 4) & 0xF,
            FadeDirection::FadeToTip.shader_id()
        );
        assert_ne!(u.packed_modes & (1 << 8), 0);
        assert_ne!(u.packed_modes & (1 << 9), 0);
        assert_ne!(u.packed_modes & (1 << 10), 0);
        assert_ne!(u.packed_modes & (1 << 11), 0);
        assert_eq!((u.packed_modes >> 16) & 0xFF, RAMP_LEN as u32);

        for i in 0..20 {
            assert!((u.data[i >> 2][i & 3] - data[i]).abs() < 1e-6);
            assert!((u.peaks[i >> 2][i & 3] - peaks[i]).abs() < 1e-6);
        }
        assert_eq!(u.data[5][0], 0.0);
        assert_eq!(u.peaks[5][0], 0.0);
        assert_eq!(u.ripples[0], [0.25, 0.75, 0.4, 0.9]);
        assert_eq!(u.ripples[1], [0.0; 4]);
        assert_eq!(dims.physical_w, 2880);
        assert_eq!(dims.physical_h, 810);

        let odd = SurfaceDimensions::from_fractional_scale_120(100, 100, 150, 80.0);
        assert_eq!((odd.physical_w, odd.physical_h), (125, 125));
    }

    #[test]
    fn fade_alpha_matches_all_three_directions() {
        assert!((apply_fade_alpha(1.0, 0.0, FadeDirection::Solid, 0.9) - 1.0).abs() < 1e-6);
        assert!((apply_fade_alpha(1.0, 0.0, FadeDirection::FadeToBase, 0.8) - 0.2).abs() < 1e-6);
        assert!((apply_fade_alpha(1.0, 1.0, FadeDirection::FadeToBase, 0.8) - 1.0).abs() < 1e-6);
        assert!((apply_fade_alpha(1.0, 0.0, FadeDirection::FadeToTip, 0.8) - 1.0).abs() < 1e-6);
        assert!((apply_fade_alpha(1.0, 1.0, FadeDirection::FadeToTip, 0.8) - 0.2).abs() < 1e-6);
    }
}
