//! Pure-Rust `tiny-skia` 0.12 CPU software fallback renderer outputting premultiplied
//! little-endian ARGB8888 (`[B, G, R, A]`) buffers directly for Wayland `wl_shm`.
//!
//! All `Pixmap`, `PathBuilder`, and curve scratch buffers are owned by [`SwRenderer`]
//! and reused across frames so steady-state rendering performs zero heap allocations.

use crate::config::{Config, MAX_BARS, Position, Style};
use crate::dsp::DspFrame;
use crate::render::{SurfaceDimensions, apply_fade_alpha};
use crate::theme::{Colors, RAMP_LEN, interpolate_ramp};
use std::f32::consts::{PI, TAU};
use tiny_skia::{
    Color, FillRule, LineCap, LineJoin, Paint, Path, PathBuilder, Pixmap, Rect, Stroke, Transform,
};

/// Cubic Bezier handle ratio approximating a 90-degree circular arc.
const CIRCLE_KAPPA: f32 = 0.552_284_8;

/// Reusable `PathBuilder` container returning `Vec` capacity via `Path::clear`.
struct PathScratch {
    builder: Option<PathBuilder>,
}

impl PathScratch {
    fn new() -> Self {
        Self {
            builder: Some(PathBuilder::new()),
        }
    }

    /// Builds a path using the retained builder, invokes `draw`, and reclaims allocations.
    fn with_path<B, D>(&mut self, build: B, draw: D)
    where
        B: FnOnce(&mut PathBuilder),
        D: FnOnce(&Path),
    {
        let mut pb = self.builder.take().unwrap_or_default();
        pb.clear();
        build(&mut pb);
        if pb.is_empty() {
            self.builder = Some(pb);
            return;
        }
        if let Some(path) = pb.finish() {
            draw(&path);
            self.builder = Some(path.clear());
        } else {
            self.builder = Some(PathBuilder::new());
        }
    }
}

/// Reusable per-renderer geometric scratch storage (pre-sized to [`MAX_BARS`]).
struct SwScratch {
    path: PathScratch,
    points: Vec<(f32, f32)>,
    points2: Vec<(f32, f32)>,
    bar_colors: Vec<[f32; 4]>,
    bar_heights: Vec<f32>,
}

impl SwScratch {
    fn new() -> Self {
        Self {
            path: PathScratch::new(),
            points: Vec::with_capacity(MAX_BARS + 2),
            points2: Vec::with_capacity(MAX_BARS + 2),
            bar_colors: Vec::with_capacity(MAX_BARS),
            bar_heights: Vec::with_capacity(MAX_BARS),
        }
    }
}

/// Reusable CPU fallback renderer targeting Wayland `wl_shm` `Argb8888` buffers.
pub struct SwRenderer {
    pixmap: Option<Pixmap>,
    mask_pixmap: Option<Pixmap>,
    scratch: SwScratch,
}

impl SwRenderer {
    /// Creates a software renderer with pre-allocated scratch buffers and lazy pixmap sizing.
    pub fn new() -> Self {
        Self {
            pixmap: None,
            mask_pixmap: None,
            scratch: SwScratch::new(),
        }
    }

    /// Ensures internal color and alpha-mask pixmaps match `(physical_w, physical_h)`.
    pub fn ensure_size(&mut self, dims: SurfaceDimensions) -> Result<(), String> {
        let w = dims.physical_w.max(1);
        let h = dims.physical_h.max(1);
        let needs_alloc = self
            .pixmap
            .as_ref()
            .is_none_or(|pm| pm.width() != w || pm.height() != h);
        if needs_alloc {
            let pm = Pixmap::new(w, h)
                .ok_or_else(|| format!("Failed allocating software pixmap ({w}x{h})"))?;
            let mask = Pixmap::new(w, h)
                .ok_or_else(|| format!("Failed allocating software mask pixmap ({w}x{h})"))?;
            self.pixmap = Some(pm);
            self.mask_pixmap = Some(mask);
        }
        Ok(())
    }

    /// Renders a live frame (`Some`) or transparent idle clear (`None`) into a premultiplied
    /// little-endian ARGB8888 (`[B, G, R, A]`) destination slice for Wayland `wl_shm`.
    pub fn render_to_bgra(
        &mut self,
        config: &Config,
        colors: &Colors,
        frame: Option<&DspFrame<'_>>,
        dims: SurfaceDimensions,
        dst_bgra: &mut [u8],
    ) -> Result<(), String> {
        let byte_len = (dims.physical_w as usize)
            .checked_mul(dims.physical_h as usize)
            .and_then(|px| px.checked_mul(4))
            .ok_or_else(|| "Software surface byte size overflow".to_string())?;
        if dst_bgra.len() < byte_len {
            return Err(format!(
                "Destination wl_shm buffer too small: {} < {byte_len}",
                dst_bgra.len()
            ));
        }

        let Some(dsp_frame) = frame else {
            dst_bgra[..byte_len].fill(0);
            return Ok(());
        };

        let rgba = self.render_frame(config, colors, dsp_frame, dims)?;
        copy_rgba_to_bgra(&rgba[..byte_len], &mut dst_bgra[..byte_len]);
        Ok(())
    }

    /// Renders `frame` into the internal premultiplied RGBA8888 pixmap and returns its byte slice.
    pub fn render_frame(
        &mut self,
        config: &Config,
        colors: &Colors,
        frame: &DspFrame<'_>,
        dims: SurfaceDimensions,
    ) -> Result<&[u8], String> {
        self.ensure_size(dims)?;

        let Some(pixmap) = self.pixmap.as_mut() else {
            return Err("Software pixmap unavailable".to_string());
        };
        let Some(mask_pixmap) = self.mask_pixmap.as_mut() else {
            return Err("Software mask pixmap unavailable".to_string());
        };
        pixmap.data_mut().fill(0);

        let n = (config.bars as usize)
            .clamp(1, MAX_BARS)
            .min(frame.data.len().max(1));
        let ramp = colors.ramp();
        let scratch = &mut self.scratch;

        scratch.bar_colors.clear();
        let denom = (n.saturating_sub(1)).max(1) as f32;
        for i in 0..n {
            let t = if n <= 1 { 0.0 } else { i as f32 / denom };
            scratch.bar_colors.push(interpolate_ramp(ramp, t));
        }

        let ctx = DrawCtx {
            config,
            ramp,
            frame,
            dims,
            bars: n,
            scale_tf: Transform::from_scale(dims.scale_factor, dims.scale_factor),
        };

        match config.style {
            Style::Bars => render_bars(pixmap, mask_pixmap, scratch, &ctx),
            Style::Segments => render_segments(pixmap, scratch, &ctx),
            Style::Dots => render_dots(pixmap, scratch, &ctx),
            Style::Wave => render_wave(pixmap, mask_pixmap, scratch, &ctx),
            Style::Line => render_line(pixmap, scratch, &ctx),
            Style::Radial => render_radial(pixmap, scratch, &ctx),
            Style::Circle => render_circle(pixmap, mask_pixmap, scratch, &ctx),
            Style::Spectrum => render_spectrum(pixmap, scratch, &ctx),
            Style::Aurora => render_aurora(pixmap, scratch, &ctx),
            Style::Psychedelic => render_psychedelic(pixmap, scratch, &ctx),
            Style::Kaleidoscope => render_kaleidoscope(pixmap, scratch, &ctx),
            Style::Nebula => render_nebula(pixmap, scratch, &ctx),
            Style::Lightning => render_lightning(pixmap, scratch, &ctx),
            Style::Perimeter => render_perimeter(pixmap, scratch, &ctx),
            Style::Monitor => render_monitor(pixmap, scratch, &ctx),
            Style::Horizon => render_horizon(pixmap, mask_pixmap, scratch, &ctx),
        }

        Ok(pixmap.data())
    }
}

impl Default for SwRenderer {
    fn default() -> Self {
        Self::new()
    }
}

/// Swizzles premultiplied RGBA8888 pixels into premultiplied little-endian ARGB8888 (`[B, G, R, A]`).
pub fn copy_rgba_to_bgra(src_rgba: &[u8], dst_bgra: &mut [u8]) {
    for (src, dst) in src_rgba
        .as_chunks::<4>()
        .0
        .iter()
        .zip(dst_bgra.as_chunks_mut::<4>().0.iter_mut())
    {
        dst[0] = src[2];
        dst[1] = src[1];
        dst[2] = src[0];
        dst[3] = src[3];
    }
}

struct DrawCtx<'a> {
    config: &'a Config,
    ramp: &'a [[f32; 4]; RAMP_LEN],
    frame: &'a DspFrame<'a>,
    dims: SurfaceDimensions,
    bars: usize,
    scale_tf: Transform,
}

impl<'a> DrawCtx<'a> {
    #[inline]
    fn logical_w(&self) -> f32 {
        self.dims.logical_w as f32
    }

    #[inline]
    fn logical_h(&self) -> f32 {
        self.dims.logical_h as f32
    }

    #[inline]
    fn content_h(&self) -> f32 {
        self.dims.content_height
    }

    #[inline]
    fn val(&self, i: usize) -> f32 {
        self.frame
            .data
            .get(i)
            .copied()
            .unwrap_or(0.0)
            .clamp(0.0, 1.0)
    }

    #[inline]
    fn peak(&self, i: usize) -> f32 {
        self.frame
            .peaks
            .get(i)
            .copied()
            .unwrap_or(0.0)
            .clamp(0.0, 1.0)
    }

    /// Evaluates the linear curve `y` coordinate in logical pixels for amplitude `val`.
    #[inline]
    fn linear_curve_y(&self, val: f32) -> f32 {
        let ch = self.content_h();
        match self.config.position {
            Position::Top => val * ch,
            Position::Bottom => self.logical_h() - val * ch,
            Position::Center => self.logical_h() * 0.5 - val * ch * 0.5,
        }
    }
}

#[inline]
fn rgba_to_color(rgba: [f32; 4], alpha_scale: f32) -> Color {
    let r = rgba[0].clamp(0.0, 1.0);
    let g = rgba[1].clamp(0.0, 1.0);
    let b = rgba[2].clamp(0.0, 1.0);
    let a = (rgba[3] * alpha_scale).clamp(0.0, 1.0);
    Color::from_rgba(r, g, b, a).unwrap_or(Color::TRANSPARENT)
}

#[inline]
fn brighten_rgba(rgba: [f32; 4], amount: f32) -> [f32; 4] {
    let t = amount.clamp(0.0, 1.0);
    [
        rgba[0] + (1.0 - rgba[0]) * t,
        rgba[1] + (1.0 - rgba[1]) * t,
        rgba[2] + (1.0 - rgba[2]) * t,
        rgba[3],
    ]
}

#[inline]
fn make_paint(color: Color) -> Paint<'static> {
    let mut paint = Paint::default();
    paint.set_color(color);
    paint.anti_alias = true;
    paint
}

#[inline]
fn round_stroke(width: f32) -> Stroke {
    Stroke {
        width: width.max(0.5),
        line_cap: LineCap::Round,
        line_join: LineJoin::Round,
        ..Stroke::default()
    }
}

/// Premultiplied `SourceOver` compositing of a single pixel into an RGBA8888 pixmap slice.
#[inline]
fn composite_premul_pixel(dst: &mut [u8], rgba: [f32; 4], cov_u8: u8) {
    let cov = cov_u8 as f32 / 255.0;
    let a = (rgba[3] * cov).clamp(0.0, 1.0);
    if a <= 0.0005 {
        return;
    }
    let sa = (a * 255.0 + 0.5) as u32;
    let sr = ((rgba[0].clamp(0.0, 1.0) * a) * 255.0 + 0.5) as u32;
    let sg = ((rgba[1].clamp(0.0, 1.0) * a) * 255.0 + 0.5) as u32;
    let sb = ((rgba[2].clamp(0.0, 1.0) * a) * 255.0 + 0.5) as u32;

    let inv_a = 255 - sa.min(255);
    dst[0] = (sr + (u32::from(dst[0]) * inv_a + 127) / 255).min(255) as u8;
    dst[1] = (sg + (u32::from(dst[1]) * inv_a + 127) / 255).min(255) as u8;
    dst[2] = (sb + (u32::from(dst[2]) * inv_a + 127) / 255).min(255) as u8;
    dst[3] = (sa + (u32::from(dst[3]) * inv_a + 127) / 255).min(255) as u8;
}

/// Appends a rectangle with independent top and bottom corner radii into `pb`.
fn push_rounded_rect(pb: &mut PathBuilder, x: f32, y: f32, w: f32, h: f32, r_top: f32, r_bot: f32) {
    if w <= 0.0 || h <= 0.0 {
        return;
    }
    let max_r = (w * 0.5).min(h * 0.5);
    let rt = r_top.clamp(0.0, max_r);
    let rb = r_bot.clamp(0.0, max_r);
    if rt <= 0.05 && rb <= 0.05 {
        if let Some(rect) = Rect::from_xywh(x, y, w, h) {
            pb.push_rect(rect);
        }
        return;
    }

    let x0 = x;
    let y0 = y;
    let x1 = x + w;
    let y1 = y + h;
    let kt = rt * CIRCLE_KAPPA;
    let kb = rb * CIRCLE_KAPPA;

    pb.move_to(x0 + rt, y0);
    pb.line_to(x1 - rt, y0);
    if rt > 0.05 {
        pb.cubic_to(x1 - rt + kt, y0, x1, y0 + rt - kt, x1, y0 + rt);
    }
    pb.line_to(x1, y1 - rb);
    if rb > 0.05 {
        pb.cubic_to(x1, y1 - rb + kb, x1 - rb + kb, y1, x1 - rb, y1);
    }
    pb.line_to(x0 + rb, y1);
    if rb > 0.05 {
        pb.cubic_to(x0 + rb - kb, y1, x0, y1 - rb + kb, x0, y1 - rb);
    }
    pb.line_to(x0, y0 + rt);
    if rt > 0.05 {
        pb.cubic_to(x0, y0 + rt - kt, x0 + rt - kt, y0, x0 + rt, y0);
    }
    pb.close();
}

/// Fills a smooth midpoint-Bezier polyline into `scratch.points`.
fn build_linear_points(ctx: &DrawCtx<'_>, out: &mut Vec<(f32, f32)>) {
    out.clear();
    let w = ctx.logical_w();
    let n = ctx.bars;
    let step = w / n as f32;
    for i in 0..n {
        let x = (i as f32 + 0.5) * step;
        let y = ctx.linear_curve_y(ctx.val(i));
        out.push((x, y));
    }
}

/// Strokes a rainbow-colored smooth curve segment-by-segment using midpoint Beziers.
#[allow(clippy::too_many_arguments)]
fn stroke_smooth_ramp_curve(
    pixmap: &mut Pixmap,
    path_scratch: &mut PathScratch,
    points: &[(f32, f32)],
    bar_colors: &[[f32; 4]],
    stroke_width: f32,
    alpha_scale: f32,
    bloom_boost: f32,
    scale_tf: Transform,
) {
    if points.len() < 2 {
        return;
    }
    let stroke = round_stroke(stroke_width);
    for i in 0..points.len() - 1 {
        let p0 = points[i];
        let p1 = points[i + 1];
        let mx = (p0.0 + p1.0) * 0.5;
        let base = bar_colors[i];
        let col = [
            (base[0] * (1.0 + bloom_boost)).min(1.0),
            (base[1] * (1.0 + bloom_boost)).min(1.0),
            (base[2] * (1.0 + bloom_boost)).min(1.0),
            base[3],
        ];
        let paint = make_paint(rgba_to_color(col, alpha_scale));
        path_scratch.with_path(
            |pb| {
                pb.move_to(p0.0, p0.1);
                pb.cubic_to(mx, p0.1, mx, p1.1, p1.0, p1.1);
            },
            |path| {
                pixmap.stroke_path(path, &paint, &stroke, scale_tf, None);
            },
        );
    }
}

// -----------------------------------------------------------------------------
// Style 0: Bars (rounded caps at top/center/bottom, exact fade, bloom, peak caps)
// -----------------------------------------------------------------------------

fn render_bars(
    pixmap: &mut Pixmap,
    mask_pixmap: &mut Pixmap,
    scratch: &mut SwScratch,
    ctx: &DrawCtx<'_>,
) {
    let w = ctx.logical_w();
    let h = ctx.logical_h();
    let ch = ctx.content_h();
    let n = ctx.bars;
    let bar_full_w = w / n as f32;
    let gap = bar_full_w * (1.0 - ctx.config.thickness);
    let bar_w = (bar_full_w - gap).max(0.5);
    let pos = ctx.config.position;
    let rounded = ctx.config.shape_rounded;
    let bloom = ctx.config.bloom;

    scratch.bar_heights.clear();
    for i in 0..n {
        scratch.bar_heights.push(ctx.val(i) * ch);
    }

    // 1. Soft bloom halo underlay drawn directly onto pixmap.
    if bloom > 0.01 {
        let expand = (bloom * 4.5).min(gap * 0.45 + 3.0);
        for i in 0..n {
            let bh = scratch.bar_heights[i];
            if bh <= 0.5 {
                continue;
            }
            let x = i as f32 * bar_full_w + gap * 0.5 - expand;
            let bw = bar_w + expand * 2.0;
            let (y, rect_h, rt, rb) = bar_rect_and_radii(pos, h, bh + expand * 1.5, bw, rounded);
            let glow_col = brighten_rgba(scratch.bar_colors[i], bloom * 0.2);
            let paint = make_paint(rgba_to_color(glow_col, bloom * 0.24));
            scratch.path.with_path(
                |pb| push_rounded_rect(pb, x, y, bw, rect_h, rt, rb),
                |path| {
                    pixmap.fill_path(path, &paint, FillRule::Winding, ctx.scale_tf, None);
                },
            );
        }
    }

    // 2. Render exact anti-aliased bar silhouettes into reusable alpha mask.
    mask_pixmap.data_mut().fill(0);
    let mask_paint = make_paint(Color::WHITE);
    for i in 0..n {
        let bh = scratch.bar_heights[i];
        if bh <= 0.25 {
            continue;
        }
        let x = i as f32 * bar_full_w + gap * 0.5;
        let (y, rect_h, rt, rb) = bar_rect_and_radii(pos, h, bh, bar_w, rounded);
        scratch.path.with_path(
            |pb| push_rounded_rect(pb, x, y, bar_w, rect_h, rt, rb),
            |path| {
                mask_pixmap.fill_path(path, &mask_paint, FillRule::Winding, ctx.scale_tf, None);
            },
        );
    }

    // 3. Shade covered mask pixels with exact fade curve and inner tip highlight.
    let pw = pixmap.width() as usize;
    let ph = pixmap.height() as usize;
    let inv_scale = 1.0 / ctx.dims.scale_factor;
    let fade_dir = ctx.config.fade_direction;
    let fade_amt = ctx.config.fade_amount;
    let inner_glow = ctx.config.inner_glow;
    let mask_data = mask_pixmap.data();
    let dst_data = pixmap.data_mut();

    for py in 0..ph {
        let ly = (py as f32 + 0.5) * inv_scale;
        let row_off = py * pw * 4;
        for px in 0..pw {
            let off = row_off + px * 4;
            let cov = mask_data[off + 3];
            if cov == 0 {
                continue;
            }
            let lx = (px as f32 + 0.5) * inv_scale;
            let idx = ((lx / bar_full_w).floor() as usize).min(n - 1);
            let bh = scratch.bar_heights[idx].max(1.0);
            let norm_y = match pos {
                Position::Top => (ly / bh).clamp(0.0, 1.0),
                Position::Bottom => ((h - ly) / bh).clamp(0.0, 1.0),
                Position::Center => ((ly - h * 0.5).abs() / (bh * 0.5).max(1.0)).clamp(0.0, 1.0),
            };
            let base = scratch.bar_colors[idx];
            let alpha = apply_fade_alpha(base[3], norm_y, fade_dir, fade_amt);
            let mut rgb = [base[0], base[1], base[2]];
            if inner_glow > 0.0 && norm_y > 0.72 {
                let rim = ((norm_y - 0.72) / 0.28) * inner_glow * 0.55;
                rgb[0] = (rgb[0] + (1.0 - rgb[0]) * rim).min(1.0);
                rgb[1] = (rgb[1] + (1.0 - rgb[1]) * rim).min(1.0);
                rgb[2] = (rgb[2] + (1.0 - rgb[2]) * rim).min(1.0);
            }
            composite_premul_pixel(
                &mut dst_data[off..off + 4],
                [rgb[0], rgb[1], rgb[2], alpha],
                cov,
            );
        }
    }

    // 4. Optional gravity peak-hold caps.
    if ctx.config.peak_caps {
        let cap_h = (ctx.config.thickness * 3.5 + 1.5).clamp(2.0, 5.0);
        let cap_r = if rounded {
            (bar_w * 0.5).min(cap_h * 0.5)
        } else {
            0.0
        };
        for i in 0..n {
            let peak = ctx.peak(i);
            if peak <= 0.001 {
                continue;
            }
            let ph_val = peak * ch;
            let x = i as f32 * bar_full_w + gap * 0.5;
            let cap_col = brighten_rgba(scratch.bar_colors[i], 0.55);
            let paint = make_paint(rgba_to_color(cap_col, 1.0));
            match pos {
                Position::Top => {
                    let y = (ph_val - cap_h * 0.5).clamp(0.0, (h - cap_h).max(0.0));
                    scratch.path.with_path(
                        |pb| push_rounded_rect(pb, x, y, bar_w, cap_h, cap_r, cap_r),
                        |path| {
                            pixmap.fill_path(path, &paint, FillRule::Winding, ctx.scale_tf, None)
                        },
                    );
                }
                Position::Bottom => {
                    let y = (h - ph_val - cap_h * 0.5).clamp(0.0, (h - cap_h).max(0.0));
                    scratch.path.with_path(
                        |pb| push_rounded_rect(pb, x, y, bar_w, cap_h, cap_r, cap_r),
                        |path| {
                            pixmap.fill_path(path, &paint, FillRule::Winding, ctx.scale_tf, None)
                        },
                    );
                }
                Position::Center => {
                    let cy = h * 0.5;
                    let half = ph_val * 0.5;
                    for y in [cy - half - cap_h * 0.5, cy + half - cap_h * 0.5] {
                        let yc = y.clamp(0.0, (h - cap_h).max(0.0));
                        scratch.path.with_path(
                            |pb| push_rounded_rect(pb, x, yc, bar_w, cap_h, cap_r, cap_r),
                            |path| {
                                pixmap.fill_path(
                                    path,
                                    &paint,
                                    FillRule::Winding,
                                    ctx.scale_tf,
                                    None,
                                )
                            },
                        );
                    }
                }
            }
        }
    }
}

fn bar_rect_and_radii(
    pos: Position,
    h: f32,
    bh: f32,
    bar_w: f32,
    rounded: bool,
) -> (f32, f32, f32, f32) {
    let clamped_h = bh.clamp(0.5, h);
    let r = if rounded {
        (bar_w * 0.5).min(clamped_h * 0.5)
    } else {
        0.0
    };
    match pos {
        Position::Top => (0.0, clamped_h, 0.0, r),
        Position::Bottom => (h - clamped_h, clamped_h, r, 0.0),
        Position::Center => (h * 0.5 - clamped_h * 0.5, clamped_h, r, r),
    }
}

// -----------------------------------------------------------------------------
// Style 1: Segments (LED blocks + rounded cells + peak cap cell)
// -----------------------------------------------------------------------------

fn render_segments(pixmap: &mut Pixmap, scratch: &mut SwScratch, ctx: &DrawCtx<'_>) {
    let w = ctx.logical_w();
    let h = ctx.logical_h();
    let ch = ctx.content_h();
    let n = ctx.bars;
    let bar_full_w = w / n as f32;
    let gap = bar_full_w * (1.0 - ctx.config.thickness);
    let bar_w = (bar_full_w - gap).max(0.5);

    let seg_n = ctx.config.segments_count.max(1) as usize;
    let pitch = ch / seg_n as f32;
    let seg_gap = (pitch * 0.26).max(1.5);
    let cell_h = (pitch - seg_gap).max(1.5);
    let cell_r = if ctx.config.shape_rounded {
        cell_h.min(bar_w) * 0.35
    } else {
        0.0
    };
    let pos = ctx.config.position;

    for i in 0..n {
        let val = ctx.val(i);
        let peak = ctx.peak(i);
        let lit = ((val * seg_n as f32).ceil() as usize).min(seg_n);
        let peak_cell = if ctx.config.peak_caps && peak > 0.001 {
            Some(
                ((peak * seg_n as f32).ceil() as usize)
                    .saturating_sub(1)
                    .min(seg_n - 1),
            )
        } else {
            None
        };
        if lit == 0 && peak_cell.is_none() {
            continue;
        }

        let x = i as f32 * bar_full_w + gap * 0.5;
        let base = scratch.bar_colors[i];

        for cell in 0..lit {
            let intensity = 0.4 + 0.6 * (cell as f32 / (lit.saturating_sub(1)).max(1) as f32);
            let norm_y = (cell as f32 + 0.5) / lit.max(1) as f32;
            let alpha = apply_fade_alpha(
                base[3],
                norm_y,
                ctx.config.fade_direction,
                ctx.config.fade_amount,
            ) * intensity;
            let paint = make_paint(rgba_to_color(base, alpha));
            draw_segment_cell(
                pixmap,
                &mut scratch.path,
                pos,
                h,
                x,
                bar_w,
                cell,
                pitch,
                seg_gap,
                cell_h,
                cell_r,
                &paint,
                ctx.scale_tf,
            );
        }

        if let Some(p_cell) = peak_cell
            && p_cell >= lit
        {
            let cap_col = brighten_rgba(base, 0.55);
            let paint = make_paint(rgba_to_color(cap_col, 1.0));
            draw_segment_cell(
                pixmap,
                &mut scratch.path,
                pos,
                h,
                x,
                bar_w,
                p_cell,
                pitch,
                seg_gap,
                cell_h,
                cell_r,
                &paint,
                ctx.scale_tf,
            );
        }
    }
}

#[allow(clippy::too_many_arguments)]
fn draw_segment_cell(
    pixmap: &mut Pixmap,
    path_scratch: &mut PathScratch,
    pos: Position,
    h: f32,
    x: f32,
    bar_w: f32,
    cell: usize,
    pitch: f32,
    seg_gap: f32,
    cell_h: f32,
    cell_r: f32,
    paint: &Paint<'_>,
    scale_tf: Transform,
) {
    match pos {
        Position::Top => {
            let y = cell as f32 * pitch + seg_gap * 0.5;
            path_scratch.with_path(
                |pb| push_rounded_rect(pb, x, y, bar_w, cell_h, cell_r, cell_r),
                |path| pixmap.fill_path(path, paint, FillRule::Winding, scale_tf, None),
            );
        }
        Position::Bottom => {
            let y = h - (cell + 1) as f32 * pitch + seg_gap * 0.5;
            path_scratch.with_path(
                |pb| push_rounded_rect(pb, x, y, bar_w, cell_h, cell_r, cell_r),
                |path| pixmap.fill_path(path, paint, FillRule::Winding, scale_tf, None),
            );
        }
        Position::Center => {
            let half_pitch = pitch * 0.5;
            let half_gap = seg_gap * 0.5;
            let ch = (half_pitch - half_gap).max(1.0);
            let cr = cell_r.min(ch * 0.5);
            let cy = h * 0.5;
            let y_up = cy - (cell + 1) as f32 * half_pitch + half_gap * 0.5;
            let y_dn = cy + cell as f32 * half_pitch + half_gap * 0.5;
            for y in [y_up, y_dn] {
                path_scratch.with_path(
                    |pb| push_rounded_rect(pb, x, y, bar_w, ch, cr, cr),
                    |path| pixmap.fill_path(path, paint, FillRule::Winding, scale_tf, None),
                );
            }
        }
    }
}

// -----------------------------------------------------------------------------
// Style 2: Dots
// -----------------------------------------------------------------------------

fn render_dots(pixmap: &mut Pixmap, scratch: &mut SwScratch, ctx: &DrawCtx<'_>) {
    let w = ctx.logical_w();
    let n = ctx.bars;
    let bar_full_w = w / n as f32;
    let gap = bar_full_w * (1.0 - ctx.config.thickness);
    let bar_w = (bar_full_w - gap).max(1.0);
    let radius = (bar_w * 0.5).max(1.0);
    let bloom = ctx.config.bloom;

    for i in 0..n {
        let val = ctx.val(i);
        if val <= 0.001 {
            continue;
        }
        let cx = i as f32 * bar_full_w + bar_full_w * 0.5;
        let cy = ctx.linear_curve_y(val);
        let base = scratch.bar_colors[i];

        if bloom > 0.01 {
            let glow_r = radius + bloom * 5.0;
            let glow_paint = make_paint(rgba_to_color(brighten_rgba(base, 0.2), bloom * 0.3));
            scratch.path.with_path(
                |pb| pb.push_circle(cx, cy, glow_r),
                |path| pixmap.fill_path(path, &glow_paint, FillRule::Winding, ctx.scale_tf, None),
            );
        }

        let paint = make_paint(rgba_to_color(base, 1.0));
        scratch.path.with_path(
            |pb| pb.push_circle(cx, cy, radius),
            |path| pixmap.fill_path(path, &paint, FillRule::Winding, ctx.scale_tf, None),
        );
    }
}

// -----------------------------------------------------------------------------
// Style 3: Wave (filled Catmull-Rom/Bezier with ramp, fade, inner glow & bloom)
// -----------------------------------------------------------------------------

fn render_wave(
    pixmap: &mut Pixmap,
    mask_pixmap: &mut Pixmap,
    scratch: &mut SwScratch,
    ctx: &DrawCtx<'_>,
) {
    build_linear_points(ctx, &mut scratch.points);
    if scratch.points.len() < 2 {
        return;
    }

    let w = ctx.logical_w();
    let h = ctx.logical_h();
    let pos = ctx.config.position;

    // 1. Optional outer bloom along crest curve(s).
    if ctx.config.bloom > 0.01 {
        let bloom_w = 6.0 + ctx.config.bloom * 12.0;
        stroke_smooth_ramp_curve(
            pixmap,
            &mut scratch.path,
            &scratch.points,
            &scratch.bar_colors,
            bloom_w,
            ctx.config.bloom * 0.25,
            0.35,
            ctx.scale_tf,
        );
        if pos == Position::Center {
            scratch.points2.clear();
            for &(x, y) in &scratch.points {
                scratch.points2.push((x, h - y));
            }
            stroke_smooth_ramp_curve(
                pixmap,
                &mut scratch.path,
                &scratch.points2,
                &scratch.bar_colors,
                bloom_w,
                ctx.config.bloom * 0.25,
                0.35,
                ctx.scale_tf,
            );
        }
    }

    // 2. Fill wave silhouette into reusable alpha mask.
    mask_pixmap.data_mut().fill(0);
    let mask_paint = make_paint(Color::WHITE);
    let pts = &scratch.points;
    scratch.path.with_path(
        |pb| match pos {
            Position::Top | Position::Bottom => {
                let base_y = if pos == Position::Top { 0.0 } else { h };
                pb.move_to(0.0, base_y);
                pb.line_to(0.0, pts[0].1);
                pb.line_to(pts[0].0, pts[0].1);
                for i in 0..pts.len() - 1 {
                    let cx = (pts[i].0 + pts[i + 1].0) * 0.5;
                    pb.cubic_to(cx, pts[i].1, cx, pts[i + 1].1, pts[i + 1].0, pts[i + 1].1);
                }
                pb.line_to(w, pts[pts.len() - 1].1);
                pb.line_to(w, base_y);
                pb.close();
            }
            Position::Center => {
                pb.move_to(0.0, pts[0].1);
                pb.line_to(pts[0].0, pts[0].1);
                for i in 0..pts.len() - 1 {
                    let cx = (pts[i].0 + pts[i + 1].0) * 0.5;
                    pb.cubic_to(cx, pts[i].1, cx, pts[i + 1].1, pts[i + 1].0, pts[i + 1].1);
                }
                pb.line_to(w, pts[pts.len() - 1].1);
                pb.line_to(w, h - pts[pts.len() - 1].1);
                for i in (0..pts.len() - 1).rev() {
                    let p_a = (pts[i + 1].0, h - pts[i + 1].1);
                    let p_b = (pts[i].0, h - pts[i].1);
                    let cx = (p_a.0 + p_b.0) * 0.5;
                    pb.cubic_to(cx, p_a.1, cx, p_b.1, p_b.0, p_b.1);
                }
                pb.line_to(0.0, h - pts[0].1);
                pb.close();
            }
        },
        |path| {
            mask_pixmap.fill_path(path, &mask_paint, FillRule::Winding, ctx.scale_tf, None);
        },
    );

    // 3. Shade covered mask pixels with horizontal Matugen ramp + vertical fade.
    shade_linear_wave_mask(pixmap, mask_pixmap, ctx);

    // 4. Crisp inner-glow crest line.
    if ctx.config.inner_glow > 0.05 {
        stroke_smooth_ramp_curve(
            pixmap,
            &mut scratch.path,
            &scratch.points,
            &scratch.bar_colors,
            2.0,
            ctx.config.inner_glow * 0.65,
            0.6,
            ctx.scale_tf,
        );
    }
}

fn shade_linear_wave_mask(pixmap: &mut Pixmap, mask_pixmap: &Pixmap, ctx: &DrawCtx<'_>) {
    let pw = pixmap.width() as usize;
    let ph = pixmap.height() as usize;
    let inv_scale = 1.0 / ctx.dims.scale_factor;
    let w = ctx.logical_w().max(1.0);
    let h = ctx.logical_h().max(1.0);
    let ch = ctx.content_h().max(1.0);
    let pos = ctx.config.position;
    let fade_dir = ctx.config.fade_direction;
    let fade_amt = ctx.config.fade_amount;
    let mask_data = mask_pixmap.data();
    let dst_data = pixmap.data_mut();

    for py in 0..ph {
        let ly = (py as f32 + 0.5) * inv_scale;
        let row_off = py * pw * 4;
        for px in 0..pw {
            let off = row_off + px * 4;
            let cov = mask_data[off + 3];
            if cov == 0 {
                continue;
            }
            let lx = (px as f32 + 0.5) * inv_scale;
            let u = (lx / w).clamp(0.0, 1.0);
            let idx = ((u * ctx.bars as f32).floor() as usize).min(ctx.bars - 1);
            let local_h = (ctx.val(idx) * ch).max(1.0);
            let norm_y = match pos {
                Position::Top => (ly / local_h).clamp(0.0, 1.0),
                Position::Bottom => ((h - ly) / local_h).clamp(0.0, 1.0),
                Position::Center => {
                    ((ly - h * 0.5).abs() / (local_h * 0.5).max(1.0)).clamp(0.0, 1.0)
                }
            };
            let base = interpolate_ramp(ctx.ramp, u);
            let alpha = apply_fade_alpha(base[3], norm_y, fade_dir, fade_amt);
            composite_premul_pixel(
                &mut dst_data[off..off + 4],
                [base[0], base[1], base[2], alpha],
                cov,
            );
        }
    }
}

// -----------------------------------------------------------------------------
// Style 4: Line
// -----------------------------------------------------------------------------

fn render_line(pixmap: &mut Pixmap, scratch: &mut SwScratch, ctx: &DrawCtx<'_>) {
    build_linear_points(ctx, &mut scratch.points);
    let lw = ctx.config.thickness * 5.0 + 1.0;
    if ctx.config.bloom > 0.01 {
        stroke_smooth_ramp_curve(
            pixmap,
            &mut scratch.path,
            &scratch.points,
            &scratch.bar_colors,
            lw + ctx.config.bloom * 10.0,
            ctx.config.bloom * 0.25,
            0.4,
            ctx.scale_tf,
        );
    }
    stroke_smooth_ramp_curve(
        pixmap,
        &mut scratch.path,
        &scratch.points,
        &scratch.bar_colors,
        lw,
        1.0,
        0.0,
        ctx.scale_tf,
    );
}

// -----------------------------------------------------------------------------
// Style 5: Radial (pulsing ring + radial bars + peak caps)
// -----------------------------------------------------------------------------

fn render_radial(pixmap: &mut Pixmap, scratch: &mut SwScratch, ctx: &DrawCtx<'_>) {
    let w = ctx.logical_w();
    let h = ctx.logical_h();
    let cx = w * 0.5;
    let cy = h * 0.5;
    let min_dim = w.min(h);
    let max_len = ctx.content_h() * 0.45;
    let ring_r = (min_dim * 0.12).min(max_len * 0.6) * (1.0 + 0.25 * ctx.frame.beat_energy);

    let n = ctx.bars;
    let arc_full = (TAU * ring_r) / n as f32;
    let arc_gap = arc_full * (1.0 - ctx.config.thickness);
    let arc_w = (arc_full - arc_gap).max(1.0);
    let rounded = ctx.config.shape_rounded;
    let bloom = ctx.config.bloom;

    // Base ring.
    let ring_paint = make_paint(rgba_to_color(ctx.ramp[0], 0.55));
    let ring_stroke = round_stroke(2.0);
    scratch.path.with_path(
        |pb| pb.push_circle(cx, cy, ring_r),
        |path| pixmap.stroke_path(path, &ring_paint, &ring_stroke, ctx.scale_tf, None),
    );

    for i in 0..n {
        let val = ctx.val(i);
        let bar_h = (max_len * val).max(2.0);
        let deg = (i as f32 / n as f32) * 360.0;
        let tf = ctx.scale_tf.pre_translate(cx, cy).pre_rotate(deg);
        let base = scratch.bar_colors[i];
        let r = if rounded {
            (arc_w * 0.5).min(bar_h * 0.5)
        } else {
            0.0
        };

        if bloom > 0.01 {
            let expand = bloom * 2.5;
            let glow_paint = make_paint(rgba_to_color(brighten_rgba(base, 0.2), bloom * 0.24));
            scratch.path.with_path(
                |pb| {
                    push_rounded_rect(
                        pb,
                        -(arc_w * 0.5 + expand),
                        ring_r,
                        arc_w + expand * 2.0,
                        bar_h + expand,
                        r,
                        r,
                    )
                },
                |path| pixmap.fill_path(path, &glow_paint, FillRule::Winding, tf, None),
            );
        }

        // Split radial bar into 3 fade bands with zero heap allocations.
        let slices = 3usize;
        let slice_h = bar_h / slices as f32;
        for s in 0..slices {
            let norm_y = (s as f32 + 0.5) / slices as f32;
            let alpha = apply_fade_alpha(
                base[3],
                norm_y,
                ctx.config.fade_direction,
                ctx.config.fade_amount,
            );
            let paint = make_paint(rgba_to_color(base, alpha));
            let y0 = ring_r + s as f32 * slice_h;
            let rt = if s == 0 { r.min(slice_h * 0.5) } else { 0.0 };
            let rb = if s + 1 == slices {
                r.min(slice_h * 0.5)
            } else {
                0.0
            };
            scratch.path.with_path(
                |pb| push_rounded_rect(pb, -arc_w * 0.5, y0, arc_w, slice_h + 0.4, rt, rb),
                |path| pixmap.fill_path(path, &paint, FillRule::Winding, tf, None),
            );
        }

        if ctx.config.peak_caps {
            let peak = ctx.peak(i);
            if peak > 0.001 {
                let peak_y = ring_r + (max_len * peak).max(2.0);
                let cap_h = 3.0;
                let cap_r = if rounded {
                    (arc_w * 0.5).min(cap_h * 0.5)
                } else {
                    0.0
                };
                let cap_paint = make_paint(rgba_to_color(brighten_rgba(base, 0.55), 1.0));
                scratch.path.with_path(
                    |pb| {
                        push_rounded_rect(
                            pb,
                            -arc_w * 0.5,
                            peak_y - cap_h * 0.5,
                            arc_w,
                            cap_h,
                            cap_r,
                            cap_r,
                        )
                    },
                    |path| pixmap.fill_path(path, &cap_paint, FillRule::Winding, tf, None),
                );
            }
        }
    }
}

// -----------------------------------------------------------------------------
// Style 6: Circle (smooth closed liquid radial blob)
// -----------------------------------------------------------------------------

fn render_circle(
    pixmap: &mut Pixmap,
    mask_pixmap: &mut Pixmap,
    scratch: &mut SwScratch,
    ctx: &DrawCtx<'_>,
) {
    let w = ctx.logical_w();
    let h = ctx.logical_h();
    let cx = w * 0.5;
    let cy = h * 0.5;
    let min_dim = w.min(h);
    let max_len = ctx.content_h() * 0.45;
    let ring_r = (min_dim * 0.12).min(max_len * 0.6);
    let n = ctx.bars;

    scratch.points.clear();
    for i in 0..n {
        let ang = (i as f32 / n as f32) * TAU + PI * 0.5;
        let radius = ring_r + max_len * ctx.val(i);
        scratch
            .points
            .push((cx + ang.cos() * radius, cy + ang.sin() * radius));
    }
    if scratch.points.len() < 3 {
        return;
    }

    let pts = &scratch.points;
    let build_loop = |pb: &mut PathBuilder| {
        let last = pts[pts.len() - 1];
        let first = pts[0];
        pb.move_to((last.0 + first.0) * 0.5, (last.1 + first.1) * 0.5);
        for k in 0..pts.len() {
            let next = pts[(k + 1) % pts.len()];
            pb.quad_to(
                pts[k].0,
                pts[k].1,
                (pts[k].0 + next.0) * 0.5,
                (pts[k].1 + next.1) * 0.5,
            );
        }
        pb.close();
    };

    // 1. Optional outer bloom stroke.
    if ctx.config.bloom > 0.01 {
        let glow_paint = make_paint(rgba_to_color(
            brighten_rgba(ctx.ramp[0], 0.25),
            ctx.config.bloom * 0.3,
        ));
        let glow_stroke = round_stroke(4.0 + ctx.config.bloom * 10.0);
        scratch.path.with_path(build_loop, |path| {
            pixmap.stroke_path(path, &glow_paint, &glow_stroke, ctx.scale_tf, None);
        });
    }

    // 2. Fill silhouette into alpha mask.
    mask_pixmap.data_mut().fill(0);
    let mask_paint = make_paint(Color::WHITE);
    scratch.path.with_path(build_loop, |path| {
        mask_pixmap.fill_path(path, &mask_paint, FillRule::Winding, ctx.scale_tf, None);
    });

    // 3. Shade covered mask pixels with horizontal ramp and radial fade.
    let pw = pixmap.width() as usize;
    let ph = pixmap.height() as usize;
    let inv_scale = 1.0 / ctx.dims.scale_factor;
    let span = (ring_r + max_len).max(1.0);
    let mask_data = mask_pixmap.data();
    let dst_data = pixmap.data_mut();

    for py in 0..ph {
        let ly = (py as f32 + 0.5) * inv_scale;
        let row_off = py * pw * 4;
        for px in 0..pw {
            let off = row_off + px * 4;
            let cov = mask_data[off + 3];
            if cov == 0 {
                continue;
            }
            let lx = (px as f32 + 0.5) * inv_scale;
            let dist = ((lx - cx).powi(2) + (ly - cy).powi(2)).sqrt();
            let norm_y = ((dist - ring_r) / max_len.max(1.0)).clamp(0.0, 1.0);
            let ramp_t = ((lx - (cx - span)) / (2.0 * span)).clamp(0.0, 1.0);
            let base = interpolate_ramp(ctx.ramp, ramp_t);
            let alpha = apply_fade_alpha(
                base[3],
                norm_y,
                ctx.config.fade_direction,
                ctx.config.fade_amount,
            );
            composite_premul_pixel(
                &mut dst_data[off..off + 4],
                [base[0], base[1], base[2], alpha],
                cov,
            );
        }
    }

    // 4. Crisp rim highlight stroke.
    let rim_paint = make_paint(rgba_to_color(
        brighten_rgba(ctx.ramp[RAMP_LEN - 1], 0.35),
        0.85,
    ));
    let rim_stroke = round_stroke(2.5);
    scratch.path.with_path(build_loop, |path| {
        pixmap.stroke_path(path, &rim_paint, &rim_stroke, ctx.scale_tf, None);
    });
}

// -----------------------------------------------------------------------------
// Style 7: Spectrum (stylized dual-beam interference fallback)
// -----------------------------------------------------------------------------

fn render_spectrum(pixmap: &mut Pixmap, scratch: &mut SwScratch, ctx: &DrawCtx<'_>) {
    build_linear_points(ctx, &mut scratch.points);
    let w = ctx.logical_w();
    let h = ctx.logical_h();
    let ch = ctx.content_h();
    let n = ctx.bars;
    let step = w / n as f32;
    let shift = ((0.04 * (ctx.frame.idle_time * 2.0).sin()) * n as f32).round() as isize;

    scratch.points2.clear();
    for i in 0..n {
        let j = ((i as isize + shift).clamp(0, (n - 1) as isize)) as usize;
        let v2 = ctx.val(j);
        let x = (i as f32 + 0.5) * step;
        let y = match ctx.config.position {
            Position::Top => v2 * ch * 0.85,
            Position::Bottom => h - v2 * ch * 0.85,
            Position::Center => h * 0.5 + v2 * ch * 0.5,
        };
        scratch.points2.push((x, y));
    }

    let lw = ctx.config.thickness * 3.5 + 1.5;
    stroke_smooth_ramp_curve(
        pixmap,
        &mut scratch.path,
        &scratch.points,
        &scratch.bar_colors,
        lw * 3.0,
        0.25,
        0.4,
        ctx.scale_tf,
    );
    stroke_smooth_ramp_curve(
        pixmap,
        &mut scratch.path,
        &scratch.points2,
        &scratch.bar_colors,
        lw * 3.0,
        0.22,
        0.4,
        ctx.scale_tf,
    );
    stroke_smooth_ramp_curve(
        pixmap,
        &mut scratch.path,
        &scratch.points,
        &scratch.bar_colors,
        lw,
        0.95,
        0.2,
        ctx.scale_tf,
    );
    stroke_smooth_ramp_curve(
        pixmap,
        &mut scratch.path,
        &scratch.points2,
        &scratch.bar_colors,
        lw * 0.85,
        0.85,
        0.3,
        ctx.scale_tf,
    );
}

// -----------------------------------------------------------------------------
// Style 8: Aurora (stylized flowing plasma ribbon fallback)
// -----------------------------------------------------------------------------

fn render_aurora(pixmap: &mut Pixmap, scratch: &mut SwScratch, ctx: &DrawCtx<'_>) {
    let w = ctx.logical_w();
    let h = ctx.logical_h();
    let ch = ctx.content_h();
    let n = ctx.bars;
    let step = w / n as f32;
    let t = ctx.frame.idle_time;

    scratch.points.clear();
    for i in 0..n {
        let u = (i as f32 + 0.5) / n as f32;
        let val = ctx.val(i);
        let wave1 = (u * 12.0 + t * 2.5).sin() * 15.0 * val;
        let wave2 = (u * 20.0 - t * 1.8).cos() * 10.0 * val;
        let y = match ctx.config.position {
            Position::Top => val * ch + wave1,
            Position::Bottom => h - val * ch - wave1,
            Position::Center => h * 0.5 + wave1 + wave2,
        };
        scratch.points.push(((i as f32 + 0.5) * step, y));
    }

    // Layered plasma ribbon strokes shifting toward aurora cyan-mint.
    stroke_smooth_ramp_curve(
        pixmap,
        &mut scratch.path,
        &scratch.points,
        &scratch.bar_colors,
        24.0,
        0.22,
        0.3,
        ctx.scale_tf,
    );
    stroke_smooth_ramp_curve(
        pixmap,
        &mut scratch.path,
        &scratch.points,
        &scratch.bar_colors,
        12.0,
        0.45,
        0.4,
        ctx.scale_tf,
    );
    let mint_paint = make_paint(rgba_to_color([0.3, 1.0, 0.8, 0.75], 1.0));
    let stroke = round_stroke(3.5);
    let pts = &scratch.points;
    if pts.len() >= 2 {
        scratch.path.with_path(
            |pb| {
                pb.move_to(pts[0].0, pts[0].1);
                for i in 0..pts.len() - 1 {
                    let mx = (pts[i].0 + pts[i + 1].0) * 0.5;
                    pb.cubic_to(mx, pts[i].1, mx, pts[i + 1].1, pts[i + 1].0, pts[i + 1].1);
                }
            },
            |path| pixmap.stroke_path(path, &mint_paint, &stroke, ctx.scale_tf, None),
        );
    }
}

// -----------------------------------------------------------------------------
// Style 9: Psychedelic (stylized concentric warped polar rings fallback)
// -----------------------------------------------------------------------------

fn render_psychedelic(pixmap: &mut Pixmap, scratch: &mut SwScratch, ctx: &DrawCtx<'_>) {
    let w = ctx.logical_w();
    let h = ctx.logical_h();
    let cx = w * 0.5;
    let cy = h * 0.5;
    let max_r = ctx.content_h() * 0.52;
    let t = ctx.frame.idle_time;
    let n = ctx.bars;

    for ring in 0..6usize {
        let phase = ((ring as f32 / 6.0) + t * 0.25).fract();
        let base_r = (phase * max_r).max(6.0);
        let alpha = (1.0 - phase * 0.75).clamp(0.15, 0.9);
        let col = [
            0.5 + 0.5 * (t * 1.4 + ring as f32 * 1.1).cos(),
            0.5 + 0.5 * (t * 1.4 + ring as f32 * 1.1 + 2.0).cos(),
            0.5 + 0.5 * (t * 1.4 + ring as f32 * 1.1 + 4.0).cos(),
            alpha,
        ];
        let paint = make_paint(rgba_to_color(col, 1.0));
        let stroke = round_stroke(2.5 + phase * 3.0);

        scratch.points.clear();
        let steps = 48usize;
        for s in 0..steps {
            let u = s as f32 / steps as f32;
            let ang = u * TAU + t * 0.6 + phase * 2.0;
            let idx = ((u * n as f32) as usize).min(n - 1);
            let r = base_r * (1.0 + 0.28 * ctx.val(idx) * (ang * 4.0).sin());
            scratch
                .points
                .push((cx + ang.cos() * r, cy + ang.sin() * r));
        }

        let pts = &scratch.points;
        scratch.path.with_path(
            |pb| {
                pb.move_to(pts[0].0, pts[0].1);
                for p in &pts[1..] {
                    pb.line_to(p.0, p.1);
                }
                pb.close();
            },
            |path| pixmap.stroke_path(path, &paint, &stroke, ctx.scale_tf, None),
        );
    }
}

// -----------------------------------------------------------------------------
// Style 10: Kaleidoscope (stylized 8-fold liquid mandala fallback)
// -----------------------------------------------------------------------------

fn render_kaleidoscope(pixmap: &mut Pixmap, scratch: &mut SwScratch, ctx: &DrawCtx<'_>) {
    let w = ctx.logical_w();
    let h = ctx.logical_h();
    let cx = w * 0.5;
    let cy = h * 0.5;
    let max_r = ctx.content_h() * 0.52;
    let t = ctx.frame.idle_time;
    let folds = 8usize;
    let n = ctx.bars;

    for ring in 0..4usize {
        let base_r = max_r * (0.25 + ring as f32 * 0.22);
        let col = interpolate_ramp(ctx.ramp, ring as f32 / 3.0);
        let paint = make_paint(rgba_to_color(
            brighten_rgba(col, 0.2),
            0.78 - ring as f32 * 0.12,
        ));
        let stroke = round_stroke(2.5 + ctx.config.bloom * 2.0);

        scratch.points.clear();
        let segs = folds * 6;
        for s in 0..segs {
            let u = s as f32 / segs as f32;
            let ang = u * TAU + t * 0.15;
            let folded = ((u * folds as f32).fract() - 0.5).abs() * 2.0;
            let idx = ((folded * (n - 1) as f32) as usize).min(n - 1);
            let r = base_r * (0.78 + 0.42 * ctx.val(idx) + 0.12 * (folded * PI * 2.0).cos());
            scratch
                .points
                .push((cx + ang.cos() * r, cy + ang.sin() * r));
        }

        let pts = &scratch.points;
        scratch.path.with_path(
            |pb| {
                pb.move_to(pts[0].0, pts[0].1);
                for p in &pts[1..] {
                    pb.line_to(p.0, p.1);
                }
                pb.close();
            },
            |path| pixmap.stroke_path(path, &paint, &stroke, ctx.scale_tf, None),
        );
    }
}

// -----------------------------------------------------------------------------
// Style 11: Nebula (stylized layered audio-reactive plasma clouds fallback)
// -----------------------------------------------------------------------------

fn render_nebula(pixmap: &mut Pixmap, scratch: &mut SwScratch, ctx: &DrawCtx<'_>) {
    let w = ctx.logical_w();
    let h = ctx.logical_h();
    let cx = w * 0.5;
    let cy = h * 0.5;
    let max_r = ctx.content_h() * 0.55;
    let t = ctx.frame.idle_time;
    let beat = ctx.frame.beat_energy;
    let n = ctx.bars;

    // Overlapping translucent nebula puffs driven by spectrum bands.
    let puffs = 12usize;
    for i in 0..puffs {
        let u = i as f32 / puffs as f32;
        let idx = ((u * n as f32) as usize).min(n - 1);
        let val = ctx.val(idx);
        let ang = u * TAU + t * 0.22 * if i % 2 == 0 { 1.0 } else { -1.0 };
        let orbit = max_r * (0.2 + 0.35 * ((i as f32 * 1.7 + t * 0.4).sin() * 0.5 + 0.5));
        let px = cx + ang.cos() * orbit;
        let py = cy + ang.sin() * orbit;
        let radius = (max_r * (0.18 + 0.25 * val + 0.12 * beat)).max(8.0);
        let col = interpolate_ramp(ctx.ramp, u);
        let paint = make_paint(rgba_to_color(col, 0.22 + 0.25 * val));
        scratch.path.with_path(
            |pb| pb.push_circle(px, py, radius),
            |path| pixmap.fill_path(path, &paint, FillRule::Winding, ctx.scale_tf, None),
        );
    }

    // Subtle stardust accents inside cloud.
    if ctx.config.stardust > 0.01 {
        let spark_paint = make_paint(rgba_to_color([0.95, 0.98, 1.0, ctx.config.stardust], 0.9));
        for s in 0..16usize {
            let f = s as f32;
            let ang = f * 2.399_963 + t * 0.1;
            let r = max_r * 0.65 * ((f * 0.37).fract());
            let sx = cx + ang.cos() * r;
            let sy = cy + ang.sin() * r;
            scratch.path.with_path(
                |pb| pb.push_circle(sx, sy, 1.8),
                |path| pixmap.fill_path(path, &spark_paint, FillRule::Winding, ctx.scale_tf, None),
            );
        }
    }
}

// -----------------------------------------------------------------------------
// Style 12: Lightning (stylized electric thunder arc fallback)
// -----------------------------------------------------------------------------

fn render_lightning(pixmap: &mut Pixmap, scratch: &mut SwScratch, ctx: &DrawCtx<'_>) {
    let w = ctx.logical_w();
    let h = ctx.logical_h();
    let ch = ctx.content_h();
    let n = ctx.bars;
    let step = w / n as f32;
    let tick = (ctx.frame.idle_time * 24.0).floor();

    scratch.points.clear();
    for i in 0..n {
        let u = (i as f32 + 0.5) / n as f32;
        let val = ctx.val(i);
        let hash = ((u * 147.3 + tick).sin() * 43_758.547).fract() - 0.5;
        let jagged = (hash * 26.0 + (u * 80.0 + ctx.frame.idle_time * 35.0).sin() * 10.0)
            * (0.2 + 0.8 * val);
        let y = match ctx.config.position {
            Position::Top => val * ch + jagged,
            Position::Bottom => h - val * ch - jagged,
            Position::Center => h * 0.5 + jagged,
        };
        scratch.points.push(((i as f32 + 0.5) * step, y));
    }

    if scratch.points.len() < 2 {
        return;
    }

    let pts = &scratch.points;
    let build_bolt = |pb: &mut PathBuilder| {
        pb.move_to(pts[0].0, pts[0].1);
        for p in &pts[1..] {
            pb.line_to(p.0, p.1);
        }
    };

    let aura_paint = make_paint(rgba_to_color([0.4, 0.8, 1.0, 0.35], 1.0));
    let aura_stroke = round_stroke(ctx.config.thickness * 8.0 + 6.0);
    scratch.path.with_path(build_bolt, |path| {
        pixmap.stroke_path(path, &aura_paint, &aura_stroke, ctx.scale_tf, None);
    });

    let core_paint = make_paint(rgba_to_color([0.96, 0.99, 1.0, 0.95], 1.0));
    let core_stroke = round_stroke(ctx.config.thickness * 2.2 + 1.0);
    scratch.path.with_path(build_bolt, |path| {
        pixmap.stroke_path(path, &core_paint, &core_stroke, ctx.scale_tf, None);
    });
}

// -----------------------------------------------------------------------------
// Style 13: Perimeter (4 inward-facing screen edge strips)
// -----------------------------------------------------------------------------

fn render_perimeter(pixmap: &mut Pixmap, scratch: &mut SwScratch, ctx: &DrawCtx<'_>) {
    let w = ctx.logical_w();
    let h = ctx.logical_h();
    let ch = ctx.content_h();
    let n = ctx.bars;

    for edge in 0..4usize {
        let (tf, length) = match edge {
            0 => (ctx.scale_tf, w),
            1 => (ctx.scale_tf.pre_translate(w, 0.0).pre_rotate(90.0), h),
            2 => (ctx.scale_tf.pre_translate(w, h).pre_rotate(180.0), w),
            _ => (ctx.scale_tf.pre_translate(0.0, h).pre_rotate(-90.0), h),
        };

        // Matches legacy exact partition so non-divisible-by-4 bar counts include the final band.
        let start = edge * n / 4;
        let end = (edge + 1) * n / 4;
        let count = end.saturating_sub(start).max(1);
        let pitch = length / count as f32;

        for i in 0..count {
            let idx = (start + i).min(n - 1);
            let depth = ch * 0.45 * ctx.val(idx) + 4.0;
            let x = i as f32 * pitch;
            let base = scratch.bar_colors[idx];

            // 3 fade slices inward from screen edge with zero heap allocations.
            let slices = 3usize;
            let slice_d = depth / slices as f32;
            for s in 0..slices {
                let norm_y = (s as f32 + 0.5) / slices as f32;
                let alpha = apply_fade_alpha(
                    base[3],
                    norm_y,
                    ctx.config.fade_direction,
                    ctx.config.fade_amount,
                );
                let paint = make_paint(rgba_to_color(base, alpha));
                if let Some(rect) =
                    Rect::from_xywh(x, s as f32 * slice_d, pitch + 0.6, slice_d + 0.4)
                {
                    pixmap.fill_rect(rect, &paint, tf, None);
                }
            }
        }
    }
}

// -----------------------------------------------------------------------------
// Style 14: Monitor (dedicated CRT phosphor oscilloscope)
// -----------------------------------------------------------------------------

fn render_monitor(pixmap: &mut Pixmap, scratch: &mut SwScratch, ctx: &DrawCtx<'_>) {
    let w = ctx.logical_w();
    let h = ctx.logical_h();
    let ch = ctx.content_h();
    let n = ctx.bars;
    let step = w / n as f32;

    let base_y = match ctx.config.position {
        Position::Top => 2.0,
        Position::Bottom => h - 2.0,
        Position::Center => h * 0.5,
    };

    // Faint baseline graticule.
    let grid_paint = make_paint(rgba_to_color(ctx.ramp[0], 0.25));
    let grid_stroke = round_stroke(1.2);
    scratch.path.with_path(
        |pb| {
            pb.move_to(0.0, base_y);
            pb.line_to(w, base_y);
        },
        |path| pixmap.stroke_path(path, &grid_paint, &grid_stroke, ctx.scale_tf, None),
    );

    scratch.points.clear();
    for i in 0..n {
        let u = (i as f32 + 0.5) / n as f32;
        let val = ctx.val(i);
        let y = match ctx.config.position {
            Position::Top => val * ch,
            Position::Bottom => h - val * ch,
            Position::Center => {
                let osc = (u * TAU * 3.0 + ctx.frame.idle_time * 3.0).sin();
                base_y - (val * 0.7 + val * 0.3 * osc) * ch * 0.48
            }
        };
        scratch.points.push(((i as f32 + 0.5) * step, y));
    }

    let lw = ctx.config.thickness * 3.2 + 1.0;
    // Wide phosphor bloom.
    stroke_smooth_ramp_curve(
        pixmap,
        &mut scratch.path,
        &scratch.points,
        &scratch.bar_colors,
        lw + 8.0 + ctx.config.bloom * 12.0,
        0.22 + ctx.config.bloom * 0.18,
        0.35,
        ctx.scale_tf,
    );
    // Colored phosphor body.
    stroke_smooth_ramp_curve(
        pixmap,
        &mut scratch.path,
        &scratch.points,
        &scratch.bar_colors,
        lw * 1.4,
        0.85,
        0.25,
        ctx.scale_tf,
    );
    // Bright near-white CRT hot core.
    let core_paint = make_paint(rgba_to_color([1.0, 1.0, 0.96, 0.9], 1.0));
    let core_stroke = round_stroke((lw * 0.55).max(1.0));
    let pts = &scratch.points;
    if pts.len() >= 2 {
        scratch.path.with_path(
            |pb| {
                pb.move_to(pts[0].0, pts[0].1);
                for i in 0..pts.len() - 1 {
                    let mx = (pts[i].0 + pts[i + 1].0) * 0.5;
                    pb.cubic_to(mx, pts[i].1, mx, pts[i + 1].1, pts[i + 1].0, pts[i + 1].1);
                }
            },
            |path| pixmap.stroke_path(path, &core_paint, &core_stroke, ctx.scale_tf, None),
        );
    }

    // Subtle CRT horizontal scanline modulation on odd physical rows.
    let pw = pixmap.width() as usize;
    let ph = pixmap.height() as usize;
    let data = pixmap.data_mut();
    for py in (1..ph).step_by(2) {
        let row = &mut data[py * pw * 4..(py + 1) * pw * 4];
        for px in row.as_chunks_mut::<4>().0 {
            if px[3] != 0 {
                px[0] = ((u16::from(px[0]) * 224) >> 8) as u8;
                px[1] = ((u16::from(px[1]) * 224) >> 8) as u8;
                px[2] = ((u16::from(px[2]) * 224) >> 8) as u8;
                px[3] = ((u16::from(px[3]) * 224) >> 8) as u8;
            }
        }
    }
}

// -----------------------------------------------------------------------------
// Style 15: Horizon (dual-layer synthwave sky wave + shimmering reflection)
// -----------------------------------------------------------------------------

fn render_horizon(
    pixmap: &mut Pixmap,
    mask_pixmap: &mut Pixmap,
    scratch: &mut SwScratch,
    ctx: &DrawCtx<'_>,
) {
    let w = ctx.logical_w();
    let h = ctx.logical_h();
    let ch = ctx.content_h();
    let n = ctx.bars;
    let step = w / n as f32;

    let (horizon_y, upper_span, lower_span) = match ctx.config.position {
        Position::Top => (ch * 0.58, ch * 0.55, ch * 0.40),
        Position::Bottom => (h - ch * 0.42, ch * 0.55, ch * 0.40),
        Position::Center => (h * 0.5, ch * 0.48, ch * 0.42),
    };

    scratch.points.clear();
    scratch.points2.clear();
    for i in 0..n {
        let x = (i as f32 + 0.5) * step;
        let val = ctx.val(i);
        scratch.points.push((x, horizon_y - val * upper_span));
        scratch.points2.push((x, horizon_y + val * lower_span));
    }
    if scratch.points.len() < 2 {
        return;
    }

    // 1. Upper sky wave filled into reusable mask and shaded.
    mask_pixmap.data_mut().fill(0);
    let mask_paint = make_paint(Color::WHITE);
    let pts_up = &scratch.points;
    scratch.path.with_path(
        |pb| {
            pb.move_to(0.0, horizon_y);
            pb.line_to(0.0, pts_up[0].1);
            pb.line_to(pts_up[0].0, pts_up[0].1);
            for i in 0..pts_up.len() - 1 {
                let cx = (pts_up[i].0 + pts_up[i + 1].0) * 0.5;
                pb.cubic_to(
                    cx,
                    pts_up[i].1,
                    cx,
                    pts_up[i + 1].1,
                    pts_up[i + 1].0,
                    pts_up[i + 1].1,
                );
            }
            pb.line_to(w, pts_up[pts_up.len() - 1].1);
            pb.line_to(w, horizon_y);
            pb.close();
        },
        |path| mask_pixmap.fill_path(path, &mask_paint, FillRule::Winding, ctx.scale_tf, None),
    );

    let pw = pixmap.width() as usize;
    let ph = pixmap.height() as usize;
    let inv_scale = 1.0 / ctx.dims.scale_factor;
    let mask_data = mask_pixmap.data();
    let dst_data = pixmap.data_mut();
    for py in 0..ph {
        let ly = (py as f32 + 0.5) * inv_scale;
        if ly > horizon_y + 2.0 {
            break;
        }
        let row_off = py * pw * 4;
        for px in 0..pw {
            let off = row_off + px * 4;
            let cov = mask_data[off + 3];
            if cov == 0 {
                continue;
            }
            let lx = (px as f32 + 0.5) * inv_scale;
            let u = (lx / w.max(1.0)).clamp(0.0, 1.0);
            let idx = ((u * n as f32).floor() as usize).min(n - 1);
            let local_h = (ctx.val(idx) * upper_span).max(1.0);
            let norm_y = ((horizon_y - ly) / local_h).clamp(0.0, 1.0);
            let base = interpolate_ramp(ctx.ramp, u);
            let alpha = apply_fade_alpha(
                base[3],
                norm_y,
                ctx.config.fade_direction,
                ctx.config.fade_amount,
            );
            composite_premul_pixel(
                &mut dst_data[off..off + 4],
                [base[0], base[1], base[2], alpha],
                cov,
            );
        }
    }

    // 2. Shimmering lower reflection via mask + horizontal water ripple bands.
    mask_pixmap.data_mut().fill(0);
    let pts_dn = &scratch.points2;
    scratch.path.with_path(
        |pb| {
            pb.move_to(0.0, horizon_y);
            pb.line_to(0.0, pts_dn[0].1);
            pb.line_to(pts_dn[0].0, pts_dn[0].1);
            for i in 0..pts_dn.len() - 1 {
                let cx = (pts_dn[i].0 + pts_dn[i + 1].0) * 0.5;
                pb.cubic_to(
                    cx,
                    pts_dn[i].1,
                    cx,
                    pts_dn[i + 1].1,
                    pts_dn[i + 1].0,
                    pts_dn[i + 1].1,
                );
            }
            pb.line_to(w, pts_dn[pts_dn.len() - 1].1);
            pb.line_to(w, horizon_y);
            pb.close();
        },
        |path| mask_pixmap.fill_path(path, &mask_paint, FillRule::Winding, ctx.scale_tf, None),
    );

    let mask_data = mask_pixmap.data();
    let dst_data = pixmap.data_mut();
    let t = ctx.frame.idle_time;
    for py in 0..ph {
        let ly = (py as f32 + 0.5) * inv_scale;
        if ly < horizon_y - 1.0 {
            continue;
        }
        let dy = (ly - horizon_y).max(0.0);
        let band = ((dy * 0.85 - t * 3.0).sin() * 0.5 + 0.5).clamp(0.0, 1.0);
        let row_off = py * pw * 4;
        for px in 0..pw {
            let off = row_off + px * 4;
            let cov = mask_data[off + 3];
            if cov == 0 {
                continue;
            }
            let lx = (px as f32 + 0.5) * inv_scale;
            let u = (lx / w.max(1.0)).clamp(0.0, 1.0);
            let idx = ((u * n as f32).floor() as usize).min(n - 1);
            let local_h = (ctx.val(idx) * lower_span).max(1.0);
            let norm_y = (dy / local_h).clamp(0.0, 1.0);
            let base = interpolate_ramp(ctx.ramp, u);
            let alpha = (1.0 - norm_y * 0.72) * (0.42 + 0.32 * band) * base[3];
            composite_premul_pixel(
                &mut dst_data[off..off + 4],
                [base[0], base[1], base[2], alpha],
                cov,
            );
        }
    }

    // 3. Horizon hairline and upper bloom accent.
    let line_paint = make_paint(rgba_to_color(brighten_rgba(ctx.ramp[0], 0.45), 0.7));
    let line_stroke = round_stroke(1.8);
    scratch.path.with_path(
        |pb| {
            pb.move_to(0.0, horizon_y);
            pb.line_to(w, horizon_y);
        },
        |path| pixmap.stroke_path(path, &line_paint, &line_stroke, ctx.scale_tf, None),
    );
}

#[cfg(test)]
#[allow(clippy::field_reassign_with_default)]
mod tests {
    use super::*;

    fn sample_frame(n: usize) -> (Vec<f32>, Vec<f32>) {
        let data: Vec<f32> = (0..n)
            .map(|i| 0.35 + 0.45 * ((i as f32 * 0.3).sin().abs()))
            .collect();
        let peaks: Vec<f32> = data.iter().map(|&v| (v + 0.15).min(1.0)).collect();
        (data, peaks)
    }

    fn count_visible_pixels(buf: &[u8]) -> usize {
        buf.as_chunks::<4>()
            .0
            .iter()
            .filter(|px| px[3] > 0 && (px[0] > 0 || px[1] > 0 || px[2] > 0))
            .count()
    }

    fn assert_premultiplied_valid(buf: &[u8]) {
        for (i, px) in buf.as_chunks::<4>().0.iter().enumerate() {
            assert!(
                px[0] <= px[3] && px[1] <= px[3] && px[2] <= px[3],
                "non-premultiplied pixel at index {i}: {px:?}"
            );
        }
    }

    #[test]
    fn every_style_position_and_bar_count_renders_visible_premultiplied_pixels() {
        let mut renderer = SwRenderer::new();
        let colors = Colors::default();
        let dims = SurfaceDimensions::new(320, 180, 1.0, 120.0);
        let mut bgra = vec![0u8; (dims.physical_w * dims.physical_h * 4) as usize];

        for bars in [16u32, 72, 256] {
            let (data, peaks) = sample_frame(bars as usize);
            let frame = DspFrame {
                data: &data,
                peaks: &peaks,
                idle_time: 1.75,
                beat_energy: 0.55,
            };
            for style in Style::ALL {
                for position in Position::ALL {
                    let mut cfg = Config::default();
                    cfg.bars = bars;
                    cfg.style = style;
                    cfg.position = position;
                    renderer
                        .render_to_bgra(&cfg, &colors, Some(&frame), dims, &mut bgra)
                        .unwrap();
                    let lit = count_visible_pixels(&bgra);
                    assert!(
                        lit > 0,
                        "zero visible pixels for style={}, position={}, bars={bars}",
                        style.as_str(),
                        position.as_str()
                    );
                    assert_premultiplied_valid(&bgra);
                }
            }
        }
    }

    #[test]
    fn peak_caps_and_rounded_caps_render_across_all_positions() {
        let mut renderer = SwRenderer::new();
        let colors = Colors::default();
        let dims = SurfaceDimensions::new(320, 180, 1.5, 120.0);
        let mut buf_plain = vec![0u8; (dims.physical_w * dims.physical_h * 4) as usize];
        let mut buf_peaks = vec![0u8; (dims.physical_w * dims.physical_h * 4) as usize];

        let data = vec![0.25_f32; 32];
        let peaks = vec![0.85_f32; 32];
        let frame = DspFrame {
            data: &data,
            peaks: &peaks,
            idle_time: 0.5,
            beat_energy: 0.25,
        };

        for style in [Style::Bars, Style::Segments, Style::Radial] {
            for position in Position::ALL {
                let mut cfg = Config::default();
                cfg.bars = 32;
                cfg.style = style;
                cfg.position = position;
                cfg.shape_rounded = true;
                cfg.peak_caps = false;
                renderer
                    .render_to_bgra(&cfg, &colors, Some(&frame), dims, &mut buf_plain)
                    .unwrap();

                cfg.peak_caps = true;
                renderer
                    .render_to_bgra(&cfg, &colors, Some(&frame), dims, &mut buf_peaks)
                    .unwrap();

                assert_ne!(
                    buf_plain,
                    buf_peaks,
                    "peak_caps had no visible effect for style={}, position={}",
                    style.as_str(),
                    position.as_str()
                );
                assert_premultiplied_valid(&buf_peaks);
            }
        }
    }

    #[test]
    fn idle_clear_zeroes_bgra_and_perimeter_uses_last_band_for_18_bars() {
        let mut renderer = SwRenderer::new();
        let colors = Colors::default();
        let dims = SurfaceDimensions::new(320, 180, 1.0, 100.0);
        let mut bgra = vec![0xAAu8; (dims.physical_w * dims.physical_h * 4) as usize];

        let mut cfg = Config::default();
        cfg.bars = 18;
        cfg.style = Style::Perimeter;

        // Idle clear (frame = None) must zero every byte.
        renderer
            .render_to_bgra(&cfg, &colors, None, dims, &mut bgra)
            .unwrap();
        assert!(bgra.iter().all(|&b| b == 0));

        // 18 is not divisible by 4; changing the 18th band must change rendered output.
        let mut low = vec![0.0_f32; 18];
        let mut high = vec![0.0_f32; 18];
        high[17] = 1.0;
        let peaks = vec![0.0_f32; 18];

        let f_low = DspFrame {
            data: &low,
            peaks: &peaks,
            idle_time: 0.0,
            beat_energy: 0.0,
        };
        let f_high = DspFrame {
            data: &high,
            peaks: &peaks,
            idle_time: 0.0,
            beat_energy: 0.0,
        };

        let mut out_low = vec![0u8; bgra.len()];
        let mut out_high = vec![0u8; bgra.len()];
        renderer
            .render_to_bgra(&cfg, &colors, Some(&f_low), dims, &mut out_low)
            .unwrap();
        renderer
            .render_to_bgra(&cfg, &colors, Some(&f_high), dims, &mut out_high)
            .unwrap();
        assert_ne!(out_low, out_high, "18th spectrum band was ignored");

        // Verify exact RGBA -> BGRA channel swap.
        let rgba = [10u8, 20, 30, 200];
        let mut swapped = [0u8; 4];
        copy_rgba_to_bgra(&rgba, &mut swapped);
        assert_eq!(swapped, [30, 20, 10, 200]);

        low[0] = 0.0;
    }
}
