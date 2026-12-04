//! Pure-Rust `tiny-skia` 0.12 CPU software fallback renderer outputting premultiplied
//! little-endian ARGB8888 (`[B, G, R, A]`) buffers directly for Wayland `wl_shm`.
//!
//! All `Pixmap`, `PathBuilder`, monotone Hermite tangent buffers, and per-column
//! shading caches are owned by [`SwRenderer`] and reused across frames so steady-state
//! rendering performs zero heap allocations.

use crate::config::{Config, FadeDirection, MAX_BARS, Position, Style};
use crate::dsp::DspFrame;
use crate::render::{MAX_RIPPLES, SurfaceDimensions, apply_fade_alpha};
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

/// Reusable per-renderer geometric and per-column shading scratch storage.
struct SwScratch {
    path: PathScratch,
    points: Vec<(f32, f32)>,
    points2: Vec<(f32, f32)>,
    tangents: Vec<f32>,
    bar_colors: Vec<[f32; 4]>,
    bar_heights: Vec<f32>,
    col_heights: Vec<f32>,
    col_colors: Vec<[f32; 4]>,
    perim_depths: [f32; 256],
    perim_colors: [[f32; 4]; 256],
}

impl SwScratch {
    fn new() -> Self {
        Self {
            path: PathScratch::new(),
            points: Vec::with_capacity(MAX_BARS + 2),
            points2: Vec::with_capacity(MAX_BARS + 2),
            tangents: Vec::with_capacity(MAX_BARS + 2),
            bar_colors: Vec::with_capacity(MAX_BARS),
            bar_heights: Vec::with_capacity(MAX_BARS),
            col_heights: Vec::new(),
            col_colors: Vec::new(),
            perim_depths: [0.0; 256],
            perim_colors: [[0.0; 4]; 256],
        }
    }

    fn ensure_columns(&mut self, physical_w: usize) {
        if self.col_heights.len() != physical_w {
            self.col_heights.resize(physical_w, 0.0);
            self.col_colors.resize(physical_w, [0.0; 4]);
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

    /// Ensures internal color/mask pixmaps and per-column caches match `(physical_w, physical_h)`.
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
            self.scratch.ensure_columns(w as usize);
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
        ripples: &[[f32; 4]; MAX_RIPPLES],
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

        let rgba = self.render_frame(config, colors, dsp_frame, dims, ripples)?;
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
        ripples: &[[f32; 4]; MAX_RIPPLES],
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
            ripples,
            bars: n,
            scale_tf: Transform::from_scale(dims.scale_factor, dims.scale_factor),
        };

        match config.style {
            Style::Bars => render_bars(pixmap, mask_pixmap, scratch, &ctx),
            Style::Segments => render_segments(pixmap, scratch, &ctx),
            Style::Dots => render_dots(pixmap, scratch, &ctx),
            Style::Wave => render_wave(pixmap, mask_pixmap, scratch, &ctx),
            Style::Line => render_line(pixmap, scratch, &ctx),
            Style::Radial => render_radial(pixmap, mask_pixmap, scratch, &ctx),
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
            Style::Ripples => render_ripples(pixmap, scratch, &ctx),
            Style::Helix => render_helix(pixmap, scratch, &ctx),
            Style::Prism => render_prism(pixmap, scratch, &ctx),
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
    ripples: &'a [[f32; 4]; MAX_RIPPLES],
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
    fn val_clamped(&self, i: isize) -> f32 {
        let idx = i.clamp(0, (self.bars.saturating_sub(1)) as isize) as usize;
        self.val(idx)
    }

    #[inline]
    fn val_wrapped(&self, i: isize) -> f32 {
        let idx = i.rem_euclid(self.bars.max(1) as isize) as usize;
        self.val(idx)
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

    #[inline]
    fn has_fade(&self) -> bool {
        self.config.fade_direction != FadeDirection::Solid && self.config.fade_amount > 0.0
    }
}

/// Fritsch-Carlson / Brodlie harmonic-mean tangent guaranteeing monotone cubic Hermite splines
/// on uniform grids without negative undershoot kinks or `> 1.0` overshoot.
#[inline]
fn hermite_tangent(da: f32, db: f32) -> f32 {
    if da * db <= 0.0 {
        0.0
    } else {
        (2.0 * da * db) / (da + db)
    }
}

/// Samples a monotone cubic Hermite spline across `[0, bars - 1]` matching `shader.wgsl`.
#[inline]
fn sample_hermite_linear(ctx: &DrawCtx<'_>, x_norm: f32) -> f32 {
    let n = ctx.bars;
    if n <= 1 {
        return ctx.val(0);
    }
    let f_idx = x_norm.clamp(0.0, 1.0) * (n - 1) as f32;
    let i = f_idx.floor() as isize;
    let t = f_idx - i as f32;

    let y0 = ctx.val_clamped(i - 1);
    let y1 = ctx.val_clamped(i);
    let y2 = ctx.val_clamped(i + 1);
    let y3 = ctx.val_clamped(i + 2);

    let m1 = hermite_tangent(y1 - y0, y2 - y1);
    let m2 = hermite_tangent(y2 - y1, y3 - y2);

    let t2 = t * t;
    let t3 = t2 * t;
    let h00 = 2.0 * t3 - 3.0 * t2 + 1.0;
    let h10 = t3 - 2.0 * t2 + t;
    let h01 = -2.0 * t3 + 3.0 * t2;
    let h11 = t3 - t2;

    (h00 * y1 + h10 * m1 + h01 * y2 + h11 * m2).clamp(0.0, 1.0)
}

/// Samples a circularly wrapped monotone cubic Hermite spline across `[0, bars)` matching `shader.wgsl`.
#[inline]
fn sample_hermite_wrapped(ctx: &DrawCtx<'_>, x_norm: f32) -> f32 {
    let n = ctx.bars;
    if n <= 1 {
        return ctx.val(0);
    }
    let f_idx = x_norm.rem_euclid(1.0) * n as f32;
    let i = f_idx.floor() as isize;
    let t = f_idx - i as f32;

    let y0 = ctx.val_wrapped(i - 1);
    let y1 = ctx.val_wrapped(i);
    let y2 = ctx.val_wrapped(i + 1);
    let y3 = ctx.val_wrapped(i + 2);

    let m1 = hermite_tangent(y1 - y0, y2 - y1);
    let m2 = hermite_tangent(y2 - y1, y3 - y2);

    let t2 = t * t;
    let t3 = t2 * t;
    let h00 = 2.0 * t3 - 3.0 * t2 + 1.0;
    let h10 = t3 - 2.0 * t2 + t;
    let h01 = -2.0 * t3 + 3.0 * t2;
    let h11 = t3 - t2;

    (h00 * y1 + h10 * m1 + h01 * y2 + h11 * m2).clamp(0.0, 1.0)
}

#[inline]
fn smoothstep(edge0: f32, edge1: f32, x: f32) -> f32 {
    let t = ((x - edge0) / (edge1 - edge0).max(1e-6)).clamp(0.0, 1.0);
    t * t * (3.0 - 2.0 * t)
}

#[inline]
fn sd_rounded_box(px: f32, py: f32, bx: f32, by: f32, r: f32) -> f32 {
    let qx = px.abs() - bx + r;
    let qy = py.abs() - by + r;
    qx.max(qy).min(0.0) + qx.max(0.0).hypot(qy.max(0.0)) - r
}

/// Populates per-node Fritsch-Carlson Y tangents for a uniformly spaced polyline in `points`.
fn compute_polyline_tangents(points: &[(f32, f32)], tangents: &mut Vec<f32>) {
    tangents.clear();
    let n = points.len();
    if n == 0 {
        return;
    }
    if n == 1 {
        tangents.push(0.0);
        return;
    }
    for i in 0..n {
        let y_prev = points[i.saturating_sub(1)].1;
        let y_curr = points[i].1;
        let y_next = points[(i + 1).min(n - 1)].1;
        tangents.push(hermite_tangent(y_curr - y_prev, y_next - y_curr));
    }
}

/// Appends exact monotone cubic Hermite segments converted to cubic Beziers
/// (`P1 = p_i + m_i / 3`, `P2 = p_{i+1} - m_{i+1} / 3`) onto `pb` starting after `points[0]`.
fn push_hermite_segments(pb: &mut PathBuilder, points: &[(f32, f32)], tangents: &[f32]) {
    for i in 0..points.len().saturating_sub(1) {
        let p0 = points[i];
        let p1 = points[i + 1];
        let dx_third = (p1.0 - p0.0) / 3.0;
        let c1y = p0.1 + tangents[i] / 3.0;
        let c2y = p1.1 - tangents[i + 1] / 3.0;
        pb.cubic_to(p0.0 + dx_third, c1y, p1.0 - dx_third, c2y, p1.0, p1.1);
    }
}

/// Appends the exact reversed vertically mirrored Hermite spline (`y' = h - y`) for Center waves.
fn push_hermite_segments_mirrored_rev(
    pb: &mut PathBuilder,
    points: &[(f32, f32)],
    tangents: &[f32],
    h: f32,
) {
    for i in (0..points.len().saturating_sub(1)).rev() {
        let p0 = points[i];
        let p1 = points[i + 1];
        let dx_third = (p1.0 - p0.0) / 3.0;
        // Reversing forward Bezier (Q0, Q1, Q2, Q3) yields control points (Q2, Q1, Q0).
        let q2x = p1.0 - dx_third;
        let q2y = h - (p1.1 - tangents[i + 1] / 3.0);
        let q1x = p0.0 + dx_third;
        let q1y = h - (p0.1 + tangents[i] / 3.0);
        pb.cubic_to(q2x, q2y, q1x, q1y, p0.0, h - p0.1);
    }
}

/// Precomputes monotone Hermite heights and ramp colors once per physical column.
fn populate_column_cache(scratch: &mut SwScratch, ctx: &DrawCtx<'_>, pw: usize, height_scale: f32) {
    scratch.ensure_columns(pw);
    let inv_scale = 1.0 / ctx.dims.scale_factor;
    let inv_w = 1.0 / ctx.logical_w().max(1.0);
    for px in 0..pw {
        let lx = (px as f32 + 0.5) * inv_scale;
        let u = (lx * inv_w).clamp(0.0, 1.0);
        scratch.col_heights[px] = sample_hermite_linear(ctx, u) * height_scale;
        scratch.col_colors[px] = interpolate_ramp(ctx.ramp, u);
    }
}

/// Zeroes only the active row range `[py_min, py_max)` inside the reusable mask pixmap.
#[inline]
fn clear_mask_rows(mask_pixmap: &mut Pixmap, py_min: usize, py_max: usize) {
    let pw = mask_pixmap.width() as usize;
    let ph = mask_pixmap.height() as usize;
    let y0 = py_min.min(ph);
    let y1 = py_max.min(ph);
    if y0 < y1 {
        let row_bytes = pw * 4;
        mask_pixmap.data_mut()[y0 * row_bytes..y1 * row_bytes].fill(0);
    }
}

/// Computes padded physical Y row bounds `[py_min, py_max)` from a logical Y span.
#[inline]
fn physical_y_bounds(y_lo: f32, y_hi: f32, scale: f32, ph: usize) -> (usize, usize) {
    let py0 = ((y_lo * scale).floor() as isize - 2).clamp(0, ph as isize) as usize;
    let py1 = ((y_hi * scale).ceil() as isize + 2).clamp(0, ph as isize) as usize;
    (py0, py1)
}

/// Computes padded physical X column bounds `[px_min, px_max)` from a logical X span.
#[inline]
fn physical_x_bounds(x_lo: f32, x_hi: f32, scale: f32, pw: usize) -> (usize, usize) {
    let px0 = ((x_lo * scale).floor() as isize - 2).clamp(0, pw as isize) as usize;
    let px1 = ((x_hi * scale).ceil() as isize + 2).clamp(0, pw as isize) as usize;
    (px0, px1)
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

/// Premultiplied `SourceOver` compositing of a single pixel into an RGBA8888 pixmap slice,
/// strictly preserving `r, g, b <= a` against rounding error.
#[inline]
fn composite_premul_pixel(dst: &mut [u8], rgba: [f32; 4], cov_u8: u8) {
    let cov = cov_u8 as f32 / 255.0;
    let a = (rgba[3] * cov).clamp(0.0, 1.0);
    if a <= 0.0005 {
        return;
    }
    let sa = ((a * 255.0 + 0.5) as u32).min(255);
    let sr = (((rgba[0].clamp(0.0, 1.0) * a) * 255.0 + 0.5) as u32).min(sa);
    let sg = (((rgba[1].clamp(0.0, 1.0) * a) * 255.0 + 0.5) as u32).min(sa);
    let sb = (((rgba[2].clamp(0.0, 1.0) * a) * 255.0 + 0.5) as u32).min(sa);

    let inv_a = 255 - sa;
    let out_a = (sa + (u32::from(dst[3]) * inv_a + 127) / 255).min(255);
    dst[0] = (sr + (u32::from(dst[0]) * inv_a + 127) / 255).min(out_a) as u8;
    dst[1] = (sg + (u32::from(dst[1]) * inv_a + 127) / 255).min(out_a) as u8;
    dst[2] = (sb + (u32::from(dst[2]) * inv_a + 127) / 255).min(out_a) as u8;
    dst[3] = out_a as u8;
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

/// Populates linear curve sample nodes aligned across `[0.0, logical_w]` (`[0, bars - 1]`).
fn build_linear_points(ctx: &DrawCtx<'_>, out: &mut Vec<(f32, f32)>) {
    out.clear();
    let w = ctx.logical_w();
    let n = ctx.bars;
    let denom = (n.saturating_sub(1)).max(1) as f32;
    for i in 0..n {
        let x = if n <= 1 { 0.0 } else { (i as f32 / denom) * w };
        let y = ctx.linear_curve_y(ctx.val(i));
        out.push((x, y));
    }
}

/// Strokes a rainbow-colored monotone Hermite curve segment-by-segment.
#[allow(clippy::too_many_arguments)]
fn stroke_hermite_ramp_curve(
    pixmap: &mut Pixmap,
    path_scratch: &mut PathScratch,
    points: &[(f32, f32)],
    tangents: &[f32],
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
        let dx_third = (p1.0 - p0.0) / 3.0;
        let c1y = p0.1 + tangents[i] / 3.0;
        let c2y = p1.1 - tangents[i + 1] / 3.0;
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
                pb.cubic_to(p0.0 + dx_third, c1y, p1.0 - dx_third, c2y, p1.0, p1.1);
            },
            |path| {
                pixmap.stroke_path(path, &paint, &stroke, scale_tf, None);
            },
        );
    }
}

// -----------------------------------------------------------------------------
// Style 0: Bars (rounded caps, tight-Y mask shading or direct Solid fill, peak caps)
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
    let mut max_bh = 0.0_f32;
    for i in 0..n {
        let bh = ctx.val(i) * ch;
        max_bh = max_bh.max(bh);
        scratch.bar_heights.push(bh);
    }

    if max_bh > 0.25 {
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
                let (y, rect_h, rt, rb) =
                    bar_rect_and_radii(pos, h, bh + expand * 1.5, bw, rounded);
                let glow_col = brighten_rgba(scratch.bar_colors[i], bloom * 0.2);
                let paint = make_paint(rgba_to_color(glow_col, bloom * 0.2));
                scratch.path.with_path(
                    |pb| push_rounded_rect(pb, x, y, bw, rect_h, rt, rb),
                    |path| {
                        pixmap.fill_path(path, &paint, FillRule::Winding, ctx.scale_tf, None);
                    },
                );
            }
        }

        // 2. Direct fill fast path when Solid fade and no inner glow; otherwise tight-Y mask pass.
        if !ctx.has_fade() && ctx.config.inner_glow <= 0.001 {
            for i in 0..n {
                let bh = scratch.bar_heights[i];
                if bh <= 0.25 {
                    continue;
                }
                let x = i as f32 * bar_full_w + gap * 0.5;
                let (y, rect_h, rt, rb) = bar_rect_and_radii(pos, h, bh, bar_w, rounded);
                let paint = make_paint(rgba_to_color(scratch.bar_colors[i], 1.0));
                scratch.path.with_path(
                    |pb| push_rounded_rect(pb, x, y, bar_w, rect_h, rt, rb),
                    |path| {
                        pixmap.fill_path(path, &paint, FillRule::Winding, ctx.scale_tf, None);
                    },
                );
            }
        } else {
            let pw = pixmap.width() as usize;
            let ph = pixmap.height() as usize;
            let (y_lo, y_hi) = match pos {
                Position::Top => (0.0, max_bh.min(h)),
                Position::Bottom => ((h - max_bh).max(0.0), h),
                Position::Center => (
                    (h * 0.5 - max_bh * 0.5).max(0.0),
                    (h * 0.5 + max_bh * 0.5).min(h),
                ),
            };
            let (py_min, py_max) = physical_y_bounds(y_lo, y_hi, ctx.dims.scale_factor, ph);
            clear_mask_rows(mask_pixmap, py_min, py_max);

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
                        mask_pixmap.fill_path(
                            path,
                            &mask_paint,
                            FillRule::Winding,
                            ctx.scale_tf,
                            None,
                        );
                    },
                );
            }

            let inv_scale = 1.0 / ctx.dims.scale_factor;
            let fade_dir = ctx.config.fade_direction;
            let fade_amt = ctx.config.fade_amount;
            let inner_glow = ctx.config.inner_glow;
            let mask_data = mask_pixmap.data();
            let dst_data = pixmap.data_mut();

            for py in py_min..py_max {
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
                        Position::Center => {
                            ((ly - h * 0.5).abs() / (bh * 0.5).max(1.0)).clamp(0.0, 1.0)
                        }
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
        }
    }

    // 3. Optional gravity peak-hold caps.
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
            let glow_paint = make_paint(rgba_to_color(brighten_rgba(base, 0.2), bloom * 0.25));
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
// Style 3: Wave (monotone Hermite Bezier + per-column cached tight-Y shading)
// -----------------------------------------------------------------------------

fn render_wave(
    pixmap: &mut Pixmap,
    mask_pixmap: &mut Pixmap,
    scratch: &mut SwScratch,
    ctx: &DrawCtx<'_>,
) {
    let mut max_val = 0.0_f32;
    for i in 0..ctx.bars {
        max_val = max_val.max(ctx.val(i));
    }
    if max_val <= 0.0005 {
        return;
    }

    build_linear_points(ctx, &mut scratch.points);
    if scratch.points.len() < 2 {
        return;
    }
    compute_polyline_tangents(&scratch.points, &mut scratch.tangents);

    let w = ctx.logical_w();
    let h = ctx.logical_h();
    let ch = ctx.content_h();
    let pos = ctx.config.position;

    // 1. Optional outer bloom along monotone crest curve(s).
    if ctx.config.bloom > 0.01 {
        let bloom_w = 6.0 + ctx.config.bloom * 12.0;
        let edge_alpha = apply_fade_alpha(1.0, 1.0, ctx.config.fade_direction, ctx.config.fade_amount);
        let bloom_alpha = ctx.config.bloom * 0.22 * edge_alpha;
        if bloom_alpha > 0.005 {
            stroke_hermite_ramp_curve(
                pixmap,
                &mut scratch.path,
                &scratch.points,
                &scratch.tangents,
                &scratch.bar_colors,
                bloom_w,
                bloom_alpha,
                0.3,
                ctx.scale_tf,
            );
            if pos == Position::Center {
                scratch.points2.clear();
                for &(x, y) in &scratch.points {
                    scratch.points2.push((x, h - y));
                }
                let rev_tangents_neg = &mut scratch.bar_heights;
                rev_tangents_neg.clear();
                for &m in &scratch.tangents {
                    rev_tangents_neg.push(-m);
                }
                stroke_hermite_ramp_curve(
                    pixmap,
                    &mut scratch.path,
                    &scratch.points2,
                    rev_tangents_neg,
                    &scratch.bar_colors,
                    bloom_w,
                    bloom_alpha,
                    0.3,
                    ctx.scale_tf,
                );
            }
        }
    }

    // 2. Fill exact monotone Hermite wave silhouette into active rows of mask_pixmap.
    let pw = pixmap.width() as usize;
    let ph = pixmap.height() as usize;
    let max_h = max_val * ch;
    let (y_lo, y_hi) = match pos {
        Position::Top => (0.0, max_h.min(h)),
        Position::Bottom => ((h - max_h).max(0.0), h),
        Position::Center => (
            (h * 0.5 - max_h * 0.5).max(0.0),
            (h * 0.5 + max_h * 0.5).min(h),
        ),
    };
    let (py_min, py_max) = physical_y_bounds(y_lo, y_hi, ctx.dims.scale_factor, ph);
    clear_mask_rows(mask_pixmap, py_min, py_max);

    let mask_paint = make_paint(Color::WHITE);
    let pts = &scratch.points;
    let tangents = &scratch.tangents;
    scratch.path.with_path(
        |pb| match pos {
            Position::Top | Position::Bottom => {
                let base_y = if pos == Position::Top { 0.0 } else { h };
                pb.move_to(0.0, base_y);
                pb.line_to(pts[0].0, pts[0].1);
                push_hermite_segments(pb, pts, tangents);
                pb.line_to(w, base_y);
                pb.close();
            }
            Position::Center => {
                pb.move_to(pts[0].0, pts[0].1);
                push_hermite_segments(pb, pts, tangents);
                pb.line_to(w, h - pts[pts.len() - 1].1);
                push_hermite_segments_mirrored_rev(pb, pts, tangents, h);
                pb.close();
            }
        },
        |path| {
            mask_pixmap.fill_path(path, &mask_paint, FillRule::Winding, ctx.scale_tf, None);
        },
    );

    // 3. Shade covered mask pixels using smooth per-column Hermite height & ramp cache.
    populate_column_cache(scratch, ctx, pw, ch);
    shade_linear_wave_mask(pixmap, mask_pixmap, scratch, ctx, py_min, py_max);

    // 4. Crisp inner-glow crest line.
    if ctx.config.inner_glow > 0.05 {
        stroke_hermite_ramp_curve(
            pixmap,
            &mut scratch.path,
            &scratch.points,
            &scratch.tangents,
            &scratch.bar_colors,
            2.0,
            ctx.config.inner_glow * 0.65,
            0.55,
            ctx.scale_tf,
        );
    }
}

fn shade_linear_wave_mask(
    pixmap: &mut Pixmap,
    mask_pixmap: &Pixmap,
    scratch: &SwScratch,
    ctx: &DrawCtx<'_>,
    py_min: usize,
    py_max: usize,
) {
    let pw = pixmap.width() as usize;
    let inv_scale = 1.0 / ctx.dims.scale_factor;
    let h = ctx.logical_h().max(1.0);
    let pos = ctx.config.position;
    let fade_dir = ctx.config.fade_direction;
    let fade_amt = ctx.config.fade_amount;
    let mask_data = mask_pixmap.data();
    let dst_data = pixmap.data_mut();
    let col_heights = &scratch.col_heights;
    let col_colors = &scratch.col_colors;

    for py in py_min..py_max {
        let ly = (py as f32 + 0.5) * inv_scale;
        let row_off = py * pw * 4;
        for px in 0..pw {
            let off = row_off + px * 4;
            let cov = mask_data[off + 3];
            if cov == 0 {
                continue;
            }
            let local_h = col_heights[px].max(1.0);
            let norm_y = match pos {
                Position::Top => (ly / local_h).clamp(0.0, 1.0),
                Position::Bottom => ((h - ly) / local_h).clamp(0.0, 1.0),
                Position::Center => {
                    ((ly - h * 0.5).abs() / (local_h * 0.5).max(1.0)).clamp(0.0, 1.0)
                }
            };
            let base = col_colors[px];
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
    compute_polyline_tangents(&scratch.points, &mut scratch.tangents);
    let lw = ctx.config.thickness * 5.0 + 1.0;
    if ctx.config.bloom > 0.01 {
        stroke_hermite_ramp_curve(
            pixmap,
            &mut scratch.path,
            &scratch.points,
            &scratch.tangents,
            &scratch.bar_colors,
            lw + ctx.config.bloom * 10.0,
            ctx.config.bloom * 0.22,
            0.35,
            ctx.scale_tf,
        );
    }
    stroke_hermite_ramp_curve(
        pixmap,
        &mut scratch.path,
        &scratch.points,
        &scratch.tangents,
        &scratch.bar_colors,
        lw,
        1.0,
        0.0,
        ctx.scale_tf,
    );
}

// -----------------------------------------------------------------------------
// Style 5: Radial (pulsing ring + seamless mask fade / direct Solid + peak caps)
// -----------------------------------------------------------------------------

fn render_radial(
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
    let ring_r = (min_dim * 0.12).min(max_len * 0.6) * (1.0 + 0.25 * ctx.frame.beat_energy);

    let n = ctx.bars;
    let arc_full = (TAU * ring_r) / n as f32;
    let arc_gap = arc_full * (1.0 - ctx.config.thickness);
    let arc_w = (arc_full - arc_gap).max(1.0);
    let rounded = ctx.config.shape_rounded;
    let bloom = ctx.config.bloom;

    scratch.bar_heights.clear();
    let mut max_bar_h = 2.0_f32;
    for i in 0..n {
        let bh = (max_len * ctx.val(i)).max(2.0);
        max_bar_h = max_bar_h.max(bh);
        scratch.bar_heights.push(bh);
    }

    // 1. Base ring.
    let ring_paint = make_paint(rgba_to_color(ctx.ramp[0], 0.55));
    let ring_stroke = round_stroke(2.0);
    scratch.path.with_path(
        |pb| pb.push_circle(cx, cy, ring_r),
        |path| pixmap.stroke_path(path, &ring_paint, &ring_stroke, ctx.scale_tf, None),
    );

    // 2. Soft bloom underlay.
    if bloom > 0.01 {
        let expand = bloom * 2.5;
        for i in 0..n {
            let bar_h = scratch.bar_heights[i];
            let deg = ((i as f32 + 0.5) / n as f32) * 360.0;
            let tf = ctx.scale_tf.pre_translate(cx, cy).pre_rotate(deg);
            let base = scratch.bar_colors[i];
            let r = if rounded {
                (arc_w * 0.5).min(bar_h * 0.5)
            } else {
                0.0
            };
            let glow_paint = make_paint(rgba_to_color(brighten_rgba(base, 0.2), bloom * 0.2));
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
    }

    // 3. Direct fill for Solid mode; single seamless mask pass for FadeToBase / FadeToTip.
    if !ctx.has_fade() {
        for i in 0..n {
            let bar_h = scratch.bar_heights[i];
            let deg = ((i as f32 + 0.5) / n as f32) * 360.0;
            let tf = ctx.scale_tf.pre_translate(cx, cy).pre_rotate(deg);
            let r = if rounded {
                (arc_w * 0.5).min(bar_h * 0.5)
            } else {
                0.0
            };
            let paint = make_paint(rgba_to_color(scratch.bar_colors[i], 1.0));
            scratch.path.with_path(
                |pb| push_rounded_rect(pb, -arc_w * 0.5, ring_r, arc_w, bar_h, r, r),
                |path| pixmap.fill_path(path, &paint, FillRule::Winding, tf, None),
            );
        }
    } else {
        let pw = pixmap.width() as usize;
        let ph = pixmap.height() as usize;
        let max_r = ring_r + max_bar_h + arc_w;
        let (px_min, px_max) = physical_x_bounds(cx - max_r, cx + max_r, ctx.dims.scale_factor, pw);
        let (py_min, py_max) = physical_y_bounds(cy - max_r, cy + max_r, ctx.dims.scale_factor, ph);
        clear_mask_rows(mask_pixmap, py_min, py_max);

        let mask_paint = make_paint(Color::WHITE);
        for i in 0..n {
            let bar_h = scratch.bar_heights[i];
            let deg = ((i as f32 + 0.5) / n as f32) * 360.0;
            let tf = ctx.scale_tf.pre_translate(cx, cy).pre_rotate(deg);
            let r = if rounded {
                (arc_w * 0.5).min(bar_h * 0.5)
            } else {
                0.0
            };
            scratch.path.with_path(
                |pb| push_rounded_rect(pb, -arc_w * 0.5, ring_r, arc_w, bar_h, r, r),
                |path| mask_pixmap.fill_path(path, &mask_paint, FillRule::Winding, tf, None),
            );
        }

        let inv_scale = 1.0 / ctx.dims.scale_factor;
        let fade_dir = ctx.config.fade_direction;
        let fade_amt = ctx.config.fade_amount;
        let mask_data = mask_pixmap.data();
        let dst_data = pixmap.data_mut();

        for py in py_min..py_max {
            let ly = (py as f32 + 0.5) * inv_scale;
            let dy = ly - cy;
            let row_off = py * pw * 4;
            for px in px_min..px_max {
                let off = row_off + px * 4;
                let cov = mask_data[off + 3];
                if cov == 0 {
                    continue;
                }
                let lx = (px as f32 + 0.5) * inv_scale;
                let dx = lx - cx;
                let dist = dx.hypot(dy);
                let ang = dy.atan2(dx).rem_euclid(TAU);
                let norm_idx = (ang - PI * 0.5).rem_euclid(TAU) / TAU;
                let idx = ((norm_idx * n as f32).floor() as usize).min(n - 1);
                let bar_h = scratch.bar_heights[idx].max(1.0);
                let norm_y = ((dist - ring_r) / bar_h).clamp(0.0, 1.0);
                let base = scratch.bar_colors[idx];
                let alpha = apply_fade_alpha(base[3], norm_y, fade_dir, fade_amt);
                composite_premul_pixel(
                    &mut dst_data[off..off + 4],
                    [base[0], base[1], base[2], alpha],
                    cov,
                );
            }
        }
    }

    // 4. Optional peak-hold caps.
    if ctx.config.peak_caps {
        let cap_h = 3.0;
        let cap_r = if rounded {
            (arc_w * 0.5).min(cap_h * 0.5)
        } else {
            0.0
        };
        for i in 0..n {
            let peak = ctx.peak(i);
            if peak <= 0.001 {
                continue;
            }
            let deg = ((i as f32 + 0.5) / n as f32) * 360.0;
            let tf = ctx.scale_tf.pre_translate(cx, cy).pre_rotate(deg);
            let peak_y = ring_r + (max_len * peak).max(2.0);
            let cap_paint = make_paint(rgba_to_color(brighten_rgba(scratch.bar_colors[i], 0.55), 1.0));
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

// -----------------------------------------------------------------------------
// Style 6: Circle (smooth closed liquid radial blob with tight X/Y mask bounds)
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
    let mut max_r = ring_r;
    for i in 0..n {
        let ang = (i as f32 / n as f32) * TAU + PI * 0.5;
        let radius = ring_r + max_len * ctx.val(i);
        max_r = max_r.max(radius);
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
            ctx.config.bloom * 0.24,
        ));
        let glow_stroke = round_stroke(4.0 + ctx.config.bloom * 10.0);
        scratch.path.with_path(build_loop, |path| {
            pixmap.stroke_path(path, &glow_paint, &glow_stroke, ctx.scale_tf, None);
        });
    }

    // 2. Fill silhouette into tight bounding rows of mask_pixmap.
    let pw = pixmap.width() as usize;
    let ph = pixmap.height() as usize;
    let (px_min, px_max) = physical_x_bounds(cx - max_r, cx + max_r, ctx.dims.scale_factor, pw);
    let (py_min, py_max) = physical_y_bounds(cy - max_r, cy + max_r, ctx.dims.scale_factor, ph);
    clear_mask_rows(mask_pixmap, py_min, py_max);

    let mask_paint = make_paint(Color::WHITE);
    scratch.path.with_path(build_loop, |path| {
        mask_pixmap.fill_path(path, &mask_paint, FillRule::Winding, ctx.scale_tf, None);
    });

    // 3. Shade covered mask pixels within tight X/Y bounds.
    let inv_scale = 1.0 / ctx.dims.scale_factor;
    let span = (ring_r + max_len).max(1.0);
    let mask_data = mask_pixmap.data();
    let dst_data = pixmap.data_mut();

    for py in py_min..py_max {
        let ly = (py as f32 + 0.5) * inv_scale;
        let dy = ly - cy;
        let row_off = py * pw * 4;
        for px in px_min..px_max {
            let off = row_off + px * 4;
            let cov = mask_data[off + 3];
            if cov == 0 {
                continue;
            }
            let lx = (px as f32 + 0.5) * inv_scale;
            let dist = (lx - cx).hypot(dy);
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
    compute_polyline_tangents(&scratch.points, &mut scratch.tangents);

    let lw = ctx.config.thickness * 3.5 + 1.5;
    stroke_hermite_ramp_curve(
        pixmap,
        &mut scratch.path,
        &scratch.points,
        &scratch.tangents,
        &scratch.bar_colors,
        lw * 3.0,
        0.24,
        0.35,
        ctx.scale_tf,
    );
    stroke_hermite_ramp_curve(
        pixmap,
        &mut scratch.path,
        &scratch.points,
        &scratch.tangents,
        &scratch.bar_colors,
        lw,
        0.95,
        0.2,
        ctx.scale_tf,
    );

    let w = ctx.logical_w();
    let h = ctx.logical_h();
    let ch = ctx.content_h();
    let n = ctx.bars;
    let denom = (n.saturating_sub(1)).max(1) as f32;
    let phase = 0.04 * (ctx.frame.idle_time * 2.0).sin();

    scratch.points2.clear();
    for i in 0..n {
        let u = if n <= 1 { 0.0 } else { i as f32 / denom };
        let v2 = sample_hermite_linear(ctx, (u + phase).clamp(0.0, 1.0));
        let x = u * w;
        let y = match ctx.config.position {
            Position::Top => v2 * ch * 0.85,
            Position::Bottom => h - v2 * ch * 0.85,
            Position::Center => h * 0.5 + v2 * ch * 0.5,
        };
        scratch.points2.push((x, y));
    }
    compute_polyline_tangents(&scratch.points2, &mut scratch.tangents);

    stroke_hermite_ramp_curve(
        pixmap,
        &mut scratch.path,
        &scratch.points2,
        &scratch.tangents,
        &scratch.bar_colors,
        lw * 3.0,
        0.2,
        0.35,
        ctx.scale_tf,
    );
    stroke_hermite_ramp_curve(
        pixmap,
        &mut scratch.path,
        &scratch.points2,
        &scratch.tangents,
        &scratch.bar_colors,
        lw * 0.85,
        0.85,
        0.25,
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
    let denom = (n.saturating_sub(1)).max(1) as f32;
    let t = ctx.frame.idle_time;

    scratch.points.clear();
    for i in 0..n {
        let u = if n <= 1 { 0.0 } else { i as f32 / denom };
        let val = ctx.val(i);
        let wave1 = (u * 12.0 + t * 2.5).sin() * 15.0 * val;
        let wave2 = (u * 20.0 - t * 1.8).cos() * 10.0 * val;
        let y = match ctx.config.position {
            Position::Top => val * ch + wave1,
            Position::Bottom => h - val * ch - wave1,
            Position::Center => h * 0.5 + wave1 + wave2,
        };
        scratch.points.push((u * w, y));
    }
    compute_polyline_tangents(&scratch.points, &mut scratch.tangents);

    stroke_hermite_ramp_curve(
        pixmap,
        &mut scratch.path,
        &scratch.points,
        &scratch.tangents,
        &scratch.bar_colors,
        24.0,
        0.2,
        0.3,
        ctx.scale_tf,
    );
    stroke_hermite_ramp_curve(
        pixmap,
        &mut scratch.path,
        &scratch.points,
        &scratch.tangents,
        &scratch.bar_colors,
        12.0,
        0.42,
        0.35,
        ctx.scale_tf,
    );
    let mint_paint = make_paint(rgba_to_color([0.3, 1.0, 0.8, 0.75], 1.0));
    let stroke = round_stroke(3.5);
    let pts = &scratch.points;
    let tangents = &scratch.tangents;
    if pts.len() >= 2 {
        scratch.path.with_path(
            |pb| {
                pb.move_to(pts[0].0, pts[0].1);
                push_hermite_segments(pb, pts, tangents);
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

#[inline]
fn hash_u32(mut x: u32) -> u32 {
    x = (x ^ (x >> 16)).wrapping_mul(0x7feb_352d);
    x = (x ^ (x >> 15)).wrapping_mul(0x846c_a68b);
    x ^ (x >> 16)
}

fn render_lightning(pixmap: &mut Pixmap, scratch: &mut SwScratch, ctx: &DrawCtx<'_>) {
    let w = ctx.logical_w();
    let h = ctx.logical_h();
    let ch = ctx.content_h();
    let n = ctx.bars;
    let denom = (n.saturating_sub(1)).max(1) as f32;
    let tick = (ctx.frame.idle_time * 24.0).floor() as u32;

    scratch.points.clear();
    for i in 0..n {
        let u = if n <= 1 { 0.0 } else { i as f32 / denom };
        let val = ctx.val(i);
        let h_bits = hash_u32((i as u32).wrapping_mul(0x9e37_79b1) ^ tick.wrapping_mul(131));
        let hash = ((h_bits >> 8) as f32 * (1.0 / 16_777_216.0)) - 0.5;
        let jagged = (hash * 26.0 + (u * 80.0 + ctx.frame.idle_time * 35.0).sin() * 10.0)
            * (0.2 + 0.8 * val);
        let y = match ctx.config.position {
            Position::Top => val * ch + jagged,
            Position::Bottom => h - val * ch - jagged,
            Position::Center => h * 0.5 + jagged,
        };
        scratch.points.push((u * w, y));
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
// Style 13: Perimeter (Seamless Medial-Axis Stadium + Rounded Cutout SDF, Zero-Alloc LUT)
// -----------------------------------------------------------------------------

#[inline]
fn perimeter_stadium_t(lx: f32, ly: f32, w: f32, h: f32) -> f32 {
    let hx = w * 0.5;
    let hy = h * 0.5;
    let px = lx - hx;
    let py = ly - hy;

    if hx >= hy {
        let a = hx - hy;
        let r = hy;
        let total_len = (4.0 * a + TAU * r).max(1.0);
        let s = if px < -a {
            let ang = py.atan2(px + a);
            if ang < 0.0 {
                r * (ang + PI)
            } else {
                1.5 * PI * r + 4.0 * a + r * (ang - 0.5 * PI)
            }
        } else if px > a {
            let ang = py.atan2(px - a);
            0.5 * PI * r + 2.0 * a + r * (ang + 0.5 * PI)
        } else if py <= 0.0 {
            0.5 * PI * r + (px + a)
        } else {
            1.5 * PI * r + 2.0 * a + (a - px)
        };
        (s / total_len).rem_euclid(1.0)
    } else {
        let a = hy - hx;
        let r = hx;
        let total_len = (4.0 * a + TAU * r).max(1.0);
        let s = if py < -a {
            let ang = (py + a).atan2(px);
            a + r * (ang + PI)
        } else if py > a {
            let ang = (py - a).atan2(px);
            3.0 * a + PI * r + r * ang
        } else if px > 0.0 {
            a + PI * r + (py + a)
        } else if py <= 0.0 {
            -py
        } else {
            3.0 * a + TAU * r + (a - py)
        };
        (s / total_len).rem_euclid(1.0)
    }
}

fn render_perimeter(pixmap: &mut Pixmap, scratch: &mut SwScratch, ctx: &DrawCtx<'_>) {
    let w = ctx.logical_w().max(1.0);
    let h = ctx.logical_h().max(1.0);
    let hx = w * 0.5;
    let hy = h * 0.5;
    let min_dim = w.min(h);
    let max_depth_cap = min_dim * 0.42;
    let depth_scale = (ctx.content_h() * 0.45).min((max_depth_cap - 4.0).max(0.0));

    let mut max_depth = 4.0_f32;
    for k in 0..256usize {
        let t = k as f32 / 256.0;
        let val = sample_hermite_wrapped(ctx, t);
        let depth = (depth_scale * val + 4.0).clamp(1.0, max_depth_cap);
        max_depth = max_depth.max(depth);
        scratch.perim_depths[k] = depth;
        let ramp_t = 0.5 - 0.5 * (TAU * t).cos();
        scratch.perim_colors[k] = interpolate_ramp(ctx.ramp, ramp_t);
    }

    let pw = pixmap.width() as usize;
    let ph = pixmap.height() as usize;
    let scale = ctx.dims.scale_factor.max(1e-4);
    let inv_scale = 1.0 / scale;
    let px_logical = inv_scale.min(1.0);
    let half_px = 0.5 * px_logical;

    let bloom = ctx.config.bloom.clamp(0.0, 1.0);
    let inner_glow = ctx.config.inner_glow.clamp(0.0, 1.0);
    let fade_dir = ctx.config.fade_direction;
    let fade_amt = ctx.config.fade_amount;

    let max_glow_margin = (28.0 * bloom).min((min_dim * 0.48 - 1.0).max(0.0));
    let band = (((max_depth * 1.2 + max_glow_margin) * scale).ceil() as usize + 2)
        .min(pw)
        .min(ph);
    let full_scan = band * 2 >= ph || band * 2 >= pw;

    let perim_depths = &scratch.perim_depths;
    let perim_colors = &scratch.perim_colors;
    let dst_data = pixmap.data_mut();

    let mut shade_pixel = |px: usize, py: usize| {
        let lx = (px as f32 + 0.5) * inv_scale;
        let ly = (py as f32 + 0.5) * inv_scale;
        let perim_t = perimeter_stadium_t(lx, ly, w, h);

        let f = perim_t * 256.0;
        let f_floor = f.floor();
        let i0 = (f_floor as usize) & 255;
        let i1 = (i0 + 1) & 255;
        let frac = f - f_floor;

        let depth = perim_depths[i0] + (perim_depths[i1] - perim_depths[i0]) * frac;
        let inner_bx = (hx - depth).max(1.0);
        let inner_by = (hy - depth).max(1.0);
        let corner_r = (depth * 0.55).clamp(0.0, (inner_bx.min(inner_by) - 0.25).max(0.0));

        let d_cutout = sd_rounded_box(lx - hx, ly - hy, inner_bx, inner_by, corner_r);
        let d_out = -d_cutout;
        let glow_margin = (28.0 * bloom).min((min_dim * 0.48 - depth).max(0.0));

        if d_out > glow_margin && d_out > half_px {
            return;
        }

        let c0 = perim_colors[i0];
        let c1 = perim_colors[i1];
        let base = [
            c0[0] + (c1[0] - c0[0]) * frac,
            c0[1] + (c1[1] - c0[1]) * frac,
            c0[2] + (c1[2] - c0[2]) * frac,
            c0[3] + (c1[3] - c0[3]) * frac,
        ];

        let body_cov = 1.0 - smoothstep(-half_px, half_px, d_out);
        let mut body_rgb = [0.0_f32; 3];
        let mut body_a = 0.0_f32;
        if body_cov > 0.0001 {
            let d_border = lx.min(w - lx).min(ly.min(h - ly)).max(0.0);
            let norm_y = (d_border / (d_border + d_cutout.max(0.0)).max(1e-4)).clamp(0.0, 1.0);
            body_a = apply_fade_alpha(base[3], norm_y, fade_dir, fade_amt);
            body_rgb = [base[0], base[1], base[2]];
            if inner_glow > 0.001 {
                let rim =
                    (-d_cutout.max(0.0) / (10.0 * inner_glow + 0.25)).exp() * inner_glow * 0.85;
                let br = (body_rgb[0] * 1.65 + 0.25).min(1.0);
                let bg = (body_rgb[1] * 1.65 + 0.25).min(1.0);
                let bb = (body_rgb[2] * 1.65 + 0.25).min(1.0);
                body_rgb[0] += (br - body_rgb[0]) * rim;
                body_rgb[1] += (bg - body_rgb[1]) * rim;
                body_rgb[2] += (bb - body_rgb[2]) * rim;
            }
        }

        let mut halo_rgb = [0.0_f32; 3];
        let mut halo_a = 0.0_f32;
        if bloom > 0.001 && glow_margin > 0.001 && d_out < glow_margin {
            let d_pos = d_out.max(0.0);
            let win = 1.0 - d_pos / glow_margin;
            let edge_a = apply_fade_alpha(base[3], 1.0, fade_dir, fade_amt);
            halo_a = (-d_pos / (7.0 * bloom + 0.25)).exp() * (win * win) * bloom * 0.42 * edge_a;
            let boost = 1.0 + 0.35 * bloom;
            halo_rgb = [
                (base[0] * boost).min(1.0),
                (base[1] * boost).min(1.0),
                (base[2] * boost).min(1.0),
            ];
        }

        let ba = body_a.clamp(0.0, 1.0) * body_cov;
        let ha = halo_a.clamp(0.0, 1.0) * (1.0 - body_cov);
        let out_a = (ba + ha).clamp(0.0, 1.0);
        if out_a <= 0.0005 {
            return;
        }
        let rgb = [
            ((body_rgb[0] * ba + halo_rgb[0] * ha) / out_a).clamp(0.0, 1.0),
            ((body_rgb[1] * ba + halo_rgb[1] * ha) / out_a).clamp(0.0, 1.0),
            ((body_rgb[2] * ba + halo_rgb[2] * ha) / out_a).clamp(0.0, 1.0),
        ];
        let off = (py * pw + px) * 4;
        composite_premul_pixel(
            &mut dst_data[off..off + 4],
            [rgb[0], rgb[1], rgb[2], out_a],
            255,
        );
    };

    if full_scan {
        for py in 0..ph {
            for px in 0..pw {
                shade_pixel(px, py);
            }
        }
    } else {
        for py in 0..band {
            for px in 0..pw {
                shade_pixel(px, py);
            }
        }
        for py in band..(ph - band) {
            for px in 0..band {
                shade_pixel(px, py);
            }
            for px in (pw - band)..pw {
                shade_pixel(px, py);
            }
        }
        for py in (ph - band)..ph {
            for px in 0..pw {
                shade_pixel(px, py);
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
    let denom = (n.saturating_sub(1)).max(1) as f32;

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
        let u = if n <= 1 { 0.0 } else { i as f32 / denom };
        let val = ctx.val(i);
        let y = match ctx.config.position {
            Position::Top => val * ch,
            Position::Bottom => h - val * ch,
            Position::Center => {
                let osc = (u * TAU * 3.0 + ctx.frame.idle_time * 3.0).sin();
                base_y - (val * 0.7 + val * 0.3 * osc) * ch * 0.48
            }
        };
        scratch.points.push((u * w, y));
    }
    compute_polyline_tangents(&scratch.points, &mut scratch.tangents);

    let lw = ctx.config.thickness * 3.2 + 1.0;
    stroke_hermite_ramp_curve(
        pixmap,
        &mut scratch.path,
        &scratch.points,
        &scratch.tangents,
        &scratch.bar_colors,
        lw + 8.0 + ctx.config.bloom * 12.0,
        0.2 + ctx.config.bloom * 0.16,
        0.35,
        ctx.scale_tf,
    );
    stroke_hermite_ramp_curve(
        pixmap,
        &mut scratch.path,
        &scratch.points,
        &scratch.tangents,
        &scratch.bar_colors,
        lw * 1.4,
        0.85,
        0.25,
        ctx.scale_tf,
    );

    let core_paint = make_paint(rgba_to_color([1.0, 1.0, 0.96, 0.9], 1.0));
    let core_stroke = round_stroke((lw * 0.55).max(1.0));
    let pts = &scratch.points;
    let tangents = &scratch.tangents;
    if pts.len() >= 2 {
        scratch.path.with_path(
            |pb| {
                pb.move_to(pts[0].0, pts[0].1);
                push_hermite_segments(pb, pts, tangents);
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
// Style 15: Horizon (monotone Hermite dual-layer sky + water reflection)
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
    let denom = (n.saturating_sub(1)).max(1) as f32;

    let (horizon_y, upper_span, lower_span) = match ctx.config.position {
        Position::Top => (ch * 0.58, ch * 0.55, ch * 0.40),
        Position::Bottom => (h - ch * 0.42, ch * 0.55, ch * 0.40),
        Position::Center => (h * 0.5, ch * 0.48, ch * 0.42),
    };

    let mut max_val = 0.0_f32;
    scratch.points.clear();
    scratch.points2.clear();
    for i in 0..n {
        let x = if n <= 1 { 0.0 } else { (i as f32 / denom) * w };
        let val = ctx.val(i);
        max_val = max_val.max(val);
        scratch.points.push((x, horizon_y - val * upper_span));
        scratch.points2.push((x, horizon_y + val * lower_span));
    }

    if scratch.points.len() >= 2 && max_val > 0.0005 {
        let pw = pixmap.width() as usize;
        let ph = pixmap.height() as usize;
        let inv_scale = 1.0 / ctx.dims.scale_factor;
        let mask_paint = make_paint(Color::WHITE);

        // Precompute smooth normalized Hermite heights (1.0 scale) and ramp colors once per column.
        populate_column_cache(scratch, ctx, pw, 1.0);

        // 1. Upper sky wave filled into tight-Y mask rows and shaded smoothly.
        compute_polyline_tangents(&scratch.points, &mut scratch.tangents);
        let (py_up_min, py_up_max) = physical_y_bounds(
            (horizon_y - max_val * upper_span).max(0.0),
            horizon_y,
            ctx.dims.scale_factor,
            ph,
        );
        clear_mask_rows(mask_pixmap, py_up_min, py_up_max);

        let pts_up = &scratch.points;
        let tangents_up = &scratch.tangents;
        scratch.path.with_path(
            |pb| {
                pb.move_to(0.0, horizon_y);
                pb.line_to(pts_up[0].0, pts_up[0].1);
                push_hermite_segments(pb, pts_up, tangents_up);
                pb.line_to(w, horizon_y);
                pb.close();
            },
            |path| mask_pixmap.fill_path(path, &mask_paint, FillRule::Winding, ctx.scale_tf, None),
        );

        let mask_data = mask_pixmap.data();
        let dst_data = pixmap.data_mut();
        for py in py_up_min..py_up_max {
            let ly = (py as f32 + 0.5) * inv_scale;
            if ly > horizon_y + 1.0 {
                break;
            }
            let row_off = py * pw * 4;
            for px in 0..pw {
                let off = row_off + px * 4;
                let cov = mask_data[off + 3];
                if cov == 0 {
                    continue;
                }
                let local_h = (scratch.col_heights[px] * upper_span).max(1.0);
                let norm_y = ((horizon_y - ly) / local_h).clamp(0.0, 1.0);
                let base = scratch.col_colors[px];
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

        // 2. Shimmering lower reflection filled into tight-Y mask rows.
        compute_polyline_tangents(&scratch.points2, &mut scratch.tangents);
        let (py_dn_min, py_dn_max) = physical_y_bounds(
            horizon_y,
            (horizon_y + max_val * lower_span).min(h),
            ctx.dims.scale_factor,
            ph,
        );
        clear_mask_rows(mask_pixmap, py_dn_min, py_dn_max);

        let pts_dn = &scratch.points2;
        let tangents_dn = &scratch.tangents;
        scratch.path.with_path(
            |pb| {
                pb.move_to(0.0, horizon_y);
                pb.line_to(pts_dn[0].0, pts_dn[0].1);
                push_hermite_segments(pb, pts_dn, tangents_dn);
                pb.line_to(w, horizon_y);
                pb.close();
            },
            |path| mask_pixmap.fill_path(path, &mask_paint, FillRule::Winding, ctx.scale_tf, None),
        );

        let mask_data = mask_pixmap.data();
        let dst_data = pixmap.data_mut();
        let t = ctx.frame.idle_time;
        for py in py_dn_min..py_dn_max {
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
                let local_h = (scratch.col_heights[px] * lower_span).max(1.0);
                let norm_y = (dy / local_h).clamp(0.0, 1.0);
                let base = scratch.col_colors[px];
                let alpha = (1.0 - norm_y * 0.72) * (0.42 + 0.32 * band) * base[3];
                composite_premul_pixel(
                    &mut dst_data[off..off + 4],
                    [base[0], base[1], base[2], alpha],
                    cov,
                );
            }
        }
    }

    // 3. Horizon hairline.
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

// -----------------------------------------------------------------------------
// Style 16: Ripples (damped concentric multi-ring strokes per active ripple slot)
// -----------------------------------------------------------------------------

fn render_ripples(pixmap: &mut Pixmap, scratch: &mut SwScratch, ctx: &DrawCtx<'_>) {
    let w = ctx.logical_w().max(1.0);
    let h = ctx.logical_h().max(1.0);
    let min_dim = w.min(h);
    let speed = min_dim * (0.28 + 0.14 * (ctx.content_h() / h).clamp(0.1, 1.0));
    let wavelength = (min_dim * (0.042 + 0.028 * ctx.config.thickness)).max(14.0);
    let base_w = 1.8 + ctx.config.thickness * 3.0;
    let bloom = ctx.config.bloom;

    for &[nx, ny, age, strength] in ctx.ripples {
        if strength <= 0.001 || !(0.0..2.4).contains(&age) {
            continue;
        }
        let fade_in = smoothstep(0.0, 0.06, age);
        let fade_out = 1.0 - smoothstep(1.55, 2.4, age);
        let amp = strength * fade_in * fade_out * (-age * 1.15).exp();
        if amp <= 0.005 {
            continue;
        }

        let cx = nx * w;
        let cy = ny * h;
        let r_front = age * speed;
        let col_t = (nx * 0.65 + ny * 0.35 + age * 0.14).fract();
        let base_col = interpolate_ramp(ctx.ramp, 0.5 - 0.5 * (TAU * col_t).cos());

        if bloom > 0.01 && r_front > 1.5 {
            let glow_paint = make_paint(rgba_to_color(
                brighten_rgba(base_col, 0.25),
                amp * bloom * 0.26,
            ));
            let glow_stroke = round_stroke(base_w + bloom * 9.0);
            scratch.path.with_path(
                |pb| pb.push_circle(cx, cy, r_front),
                |path| pixmap.stroke_path(path, &glow_paint, &glow_stroke, ctx.scale_tf, None),
            );
        }

        let r_trail = r_front - wavelength * 0.85;
        if r_trail > 2.0 {
            let trail_paint = make_paint(rgba_to_color(base_col, amp * 0.45));
            let trail_stroke = round_stroke((base_w * 0.72).max(1.0));
            scratch.path.with_path(
                |pb| pb.push_circle(cx, cy, r_trail),
                |path| pixmap.stroke_path(path, &trail_paint, &trail_stroke, ctx.scale_tf, None),
            );
        }

        let r_lead = r_front + wavelength * 0.65;
        if r_lead > 2.0 {
            let lead_paint = make_paint(rgba_to_color(brighten_rgba(base_col, 0.3), amp * 0.28));
            let lead_stroke = round_stroke((base_w * 0.6).max(0.8));
            scratch.path.with_path(
                |pb| pb.push_circle(cx, cy, r_lead),
                |path| pixmap.stroke_path(path, &lead_paint, &lead_stroke, ctx.scale_tf, None),
            );
        }

        if r_front > 1.0 {
            let crest_col = brighten_rgba(base_col, 0.35 + 0.35 * ctx.config.specular_shine);
            let crest_paint = make_paint(rgba_to_color(crest_col, (amp * 0.92).clamp(0.0, 1.0)));
            let crest_stroke = round_stroke(base_w);
            scratch.path.with_path(
                |pb| pb.push_circle(cx, cy, r_front),
                |path| pixmap.stroke_path(path, &crest_paint, &crest_stroke, ctx.scale_tf, None),
            );
        }
    }
}

// -----------------------------------------------------------------------------
// Style 17: Helix (depth-sorted pseudo-3D DNA double strands + base-pair rungs)
// -----------------------------------------------------------------------------

fn render_helix(pixmap: &mut Pixmap, scratch: &mut SwScratch, ctx: &DrawCtx<'_>) {
    let w = ctx.logical_w().max(1.0);
    let h = ctx.logical_h().max(1.0);
    let ch = ctx.content_h();
    let (axis_y, max_amp) = match ctx.config.position {
        Position::Top => (ch * 0.5, ch * 0.44),
        Position::Bottom => (h - ch * 0.5, ch * 0.44),
        Position::Center => (h * 0.5, ch * 0.46),
    };

    let steps = 72usize;
    let turns = 3.0_f32;
    let freq = TAU * turns;
    let t_shift = ctx.frame.idle_time * 2.2;

    scratch.points.clear();
    scratch.points2.clear();
    for i in 0..steps {
        let u = i as f32 / (steps - 1) as f32;
        let val = sample_hermite_linear(ctx, u);
        let env = max_amp * (0.14 + 0.86 * val);
        let s = (u * freq - t_shift).sin();
        let x = u * w;
        scratch.points.push((x, axis_y + env * s));
        scratch.points2.push((x, axis_y - env * s));
    }

    let base_w = (ctx.config.thickness * 4.0 + 1.4) * 2.0;
    let bloom = ctx.config.bloom;
    let path_scratch = &mut scratch.path;
    let pts_a = &scratch.points;
    let pts_b = &scratch.points2;

    // Helper closure for stroking one depth-shaded strand segment.
    let draw_strand_seg = |pixmap: &mut Pixmap,
                           path_scratch: &mut PathScratch,
                           i: usize,
                           is_a: bool,
                           depth_01: f32| {
        let p0 = if is_a { pts_a[i] } else { pts_b[i] };
        let p1 = if is_a { pts_a[i + 1] } else { pts_b[i + 1] };
        let u = (i as f32 + 0.5) / (steps - 1) as f32;
        let ramp_t = if is_a { u } else { 1.0 - u };
        let base = interpolate_ramp(ctx.ramp, ramp_t);
        let shade = 0.58 + 0.52 * depth_01;
        let alpha_depth = 0.62 + 0.38 * depth_01;
        let sw = base_w * (0.70 + 0.44 * depth_01);
        let shaded = [
            (base[0] * shade).min(1.0),
            (base[1] * shade).min(1.0),
            (base[2] * shade).min(1.0),
            base[3],
        ];

        if bloom > 0.01 {
            let glow_paint = make_paint(rgba_to_color(
                brighten_rgba(shaded, 0.25),
                bloom * 0.22 * alpha_depth,
            ));
            let glow_stroke = round_stroke(sw + bloom * 8.0);
            path_scratch.with_path(
                |pb| {
                    pb.move_to(p0.0, p0.1);
                    pb.line_to(p1.0, p1.1);
                },
                |path| pixmap.stroke_path(path, &glow_paint, &glow_stroke, ctx.scale_tf, None),
            );
        }

        let paint = make_paint(rgba_to_color(shaded, alpha_depth));
        let stroke = round_stroke(sw);
        path_scratch.with_path(
            |pb| {
                pb.move_to(p0.0, p0.1);
                pb.line_to(p1.0, p1.1);
            },
            |path| pixmap.stroke_path(path, &paint, &stroke, ctx.scale_tf, None),
        );
    };

    // 1. Rear strand segments.
    for i in 0..steps - 1 {
        let u = (i as f32 + 0.5) / (steps - 1) as f32;
        let c = (u * freq - t_shift).cos();
        if c >= 0.0 {
            draw_strand_seg(pixmap, path_scratch, i, false, 0.5 - 0.5 * c);
        } else {
            draw_strand_seg(pixmap, path_scratch, i, true, 0.5 + 0.5 * c);
        }
    }

    // 2. Base-pair rungs between strands.
    let rung_step = PI * 0.25;
    let k_min = ((-t_shift) / rung_step).ceil() as i32;
    let k_max = ((freq - t_shift) / rung_step).floor() as i32;
    let rung_w = (base_w * 0.34).max(1.5);
    let rung_stroke = round_stroke(rung_w);
    for k in k_min..=k_max {
        let phase = k as f32 * rung_step;
        let u = (phase + t_shift) / freq;
        if !(0.0..=1.0).contains(&u) {
            continue;
        }
        let s = phase.sin();
        let vis = smoothstep(0.08, 0.26, s.abs());
        if vis <= 0.001 {
            continue;
        }
        let val = sample_hermite_linear(ctx, u);
        let env = max_amp * (0.14 + 0.86 * val);
        let half_y = (env * s).abs();
        let rx = u * w;
        let ca = interpolate_ramp(ctx.ramp, u);
        let cb = interpolate_ramp(ctx.ramp, 1.0 - u);
        let mid_col = [
            (ca[0] + cb[0]) * 0.5,
            (ca[1] + cb[1]) * 0.5,
            (ca[2] + cb[2]) * 0.5,
            (ca[3] + cb[3]) * 0.5,
        ];
        let paint = make_paint(rgba_to_color(
            brighten_rgba(mid_col, ctx.config.inner_glow * 0.25),
            0.78 * vis,
        ));
        path_scratch.with_path(
            |pb| {
                pb.move_to(rx, axis_y - half_y);
                pb.line_to(rx, axis_y + half_y);
            },
            |path| pixmap.stroke_path(path, &paint, &rung_stroke, ctx.scale_tf, None),
        );
    }

    // 3. Front strand segments.
    for i in 0..steps - 1 {
        let u = (i as f32 + 0.5) / (steps - 1) as f32;
        let c = (u * freq - t_shift).cos();
        if c >= 0.0 {
            draw_strand_seg(pixmap, path_scratch, i, true, 0.5 + 0.5 * c);
        } else {
            draw_strand_seg(pixmap, path_scratch, i, false, 0.5 - 0.5 * c);
        }
    }
}

// -----------------------------------------------------------------------------
// Style 18: Prism (concentric Hermite harmonic resonance rings + dispersion accents)
// -----------------------------------------------------------------------------

fn render_prism(pixmap: &mut Pixmap, scratch: &mut SwScratch, ctx: &DrawCtx<'_>) {
    let w = ctx.logical_w().max(1.0);
    let h = ctx.logical_h().max(1.0);
    let cx = w * 0.5;
    let cy = h * 0.5;
    let min_dim = w.min(h);
    let max_r = (min_dim * 0.46).min(ctx.content_h() * 0.52 + min_dim * 0.14);
    let base_w = (ctx.config.thickness * 3.0 + 1.3) * 1.8;
    let bloom = ctx.config.bloom;
    let beat = ctx.frame.beat_energy;
    let t = ctx.frame.idle_time;
    let steps = 72usize;

    // 1. Subtle 6-fold radial prismatic refraction spokes.
    let spoke_paint = make_paint(rgba_to_color(
        brighten_rgba(ctx.ramp[0], 0.45),
        0.24 + 0.16 * ctx.config.specular_shine,
    ));
    let spoke_stroke = round_stroke(1.4);
    let r_spoke_in = max_r * (0.24 + 0.08 * beat);
    let r_spoke_out = max_r * 0.88;
    for k in 0..6usize {
        let ang = (k as f32 / 6.0) * TAU + t * 0.14;
        let ca = ang.cos();
        let sa = ang.sin();
        scratch.path.with_path(
            |pb| {
                pb.move_to(cx + ca * r_spoke_in, cy + sa * r_spoke_in);
                pb.line_to(cx + ca * r_spoke_out, cy + sa * r_spoke_out);
            },
            |path| pixmap.stroke_path(path, &spoke_paint, &spoke_stroke, ctx.scale_tf, None),
        );
    }

    // Helper to build a smooth closed quadratic loop from `pts`.
    let stroke_closed_loop = |pixmap: &mut Pixmap,
                              path_scratch: &mut PathScratch,
                              pts: &[(f32, f32)],
                              paint: &Paint<'_>,
                              stroke: &Stroke| {
        if pts.len() < 3 {
            return;
        }
        path_scratch.with_path(
            |pb| {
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
            },
            |path| pixmap.stroke_path(path, paint, stroke, ctx.scale_tf, None),
        );
    };

    // 2. Inner bass-pulsed crystalline core ring.
    scratch.points.clear();
    let core_amp = max_r * (0.014 + 0.024 * beat);
    let core_base = max_r * (0.23 + 0.08 * beat);
    for s in 0..steps {
        let u = s as f32 / steps as f32;
        let ang = u * TAU - PI * 0.5;
        let r = core_base + core_amp * (ang * 6.0 - t * 0.9).cos();
        scratch
            .points
            .push((cx + ang.cos() * r, cy + ang.sin() * r));
    }
    let core_col = brighten_rgba(interpolate_ramp(ctx.ramp, 0.15), 0.25 + 0.25 * beat);
    if bloom > 0.01 {
        let gp = make_paint(rgba_to_color(core_col, bloom * 0.24));
        let gs = round_stroke(base_w + bloom * 8.0);
        stroke_closed_loop(pixmap, &mut scratch.path, &scratch.points, &gp, &gs);
    }
    let core_paint = make_paint(rgba_to_color(core_col, 0.95));
    let core_stroke = round_stroke(base_w * 0.9);
    stroke_closed_loop(
        pixmap,
        &mut scratch.path,
        &scratch.points,
        &core_paint,
        &core_stroke,
    );

    // 3. Midrange circular Hermite crystalline lobe ring.
    scratch.points.clear();
    let mid_base = max_r * 0.46;
    let mid_span = max_r * 0.25;
    for s in 0..steps {
        let u = s as f32 / steps as f32;
        let ang = u * TAU - PI * 0.5;
        let r = mid_base + mid_span * sample_hermite_wrapped(ctx, u);
        scratch
            .points
            .push((cx + ang.cos() * r, cy + ang.sin() * r));
    }
    let mid_col = interpolate_ramp(ctx.ramp, 0.5);
    if bloom > 0.01 {
        let gp = make_paint(rgba_to_color(brighten_rgba(mid_col, 0.2), bloom * 0.26));
        let gs = round_stroke(base_w + bloom * 9.0);
        stroke_closed_loop(pixmap, &mut scratch.path, &scratch.points, &gp, &gs);
    }
    let mid_paint = make_paint(rgba_to_color(mid_col, 0.95));
    let mid_stroke = round_stroke(base_w);
    stroke_closed_loop(
        pixmap,
        &mut scratch.path,
        &scratch.points,
        &mid_paint,
        &mid_stroke,
    );

    // 4. Outer chromatic-dispersion resonance ring (red/blue offset + center ring).
    let out_base = max_r * 0.76;
    let out_span = max_r * 0.16;
    let disp_base = 2.0 + 2.2 * beat;
    let out_col = interpolate_ramp(ctx.ramp, 0.85);
    let out_w = (base_w * 0.75).max(1.2);

    for (dr, tint, alpha) in [
        (disp_base, [1.0, 0.45, 0.55, out_col[3]], 0.58),
        (-disp_base, [0.45, 0.72, 1.0, out_col[3]], 0.58),
        (0.0, out_col, 0.92),
    ] {
        scratch.points.clear();
        for s in 0..steps {
            let u = s as f32 / steps as f32;
            let ang = u * TAU - PI * 0.5;
            let out_norm = (u + 0.25 + t * 0.03).rem_euclid(1.0);
            let v = sample_hermite_wrapped(ctx, out_norm);
            let r = (out_base + out_span * v + dr * (0.6 + v)).max(2.0);
            scratch
                .points
                .push((cx + ang.cos() * r, cy + ang.sin() * r));
        }
        let paint = make_paint(rgba_to_color(tint, alpha));
        let stroke = round_stroke(out_w);
        stroke_closed_loop(pixmap, &mut scratch.path, &scratch.points, &paint, &stroke);
    }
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
        let mut active_ripples = [[0.0_f32; 4]; MAX_RIPPLES];
        active_ripples[0] = [0.5, 0.5, 0.35, 0.9];
        active_ripples[1] = [0.3, 0.6, 0.7, 0.75];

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
                        .render_to_bgra(
                            &cfg,
                            &colors,
                            Some(&frame),
                            dims,
                            &active_ripples,
                            &mut bgra,
                        )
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
        let empty_ripples = [[0.0_f32; 4]; MAX_RIPPLES];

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
                    .render_to_bgra(
                        &cfg,
                        &colors,
                        Some(&frame),
                        dims,
                        &empty_ripples,
                        &mut buf_plain,
                    )
                    .unwrap();

                cfg.peak_caps = true;
                renderer
                    .render_to_bgra(
                        &cfg,
                        &colors,
                        Some(&frame),
                        dims,
                        &empty_ripples,
                        &mut buf_peaks,
                    )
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
        let empty_ripples = [[0.0_f32; 4]; MAX_RIPPLES];

        let mut cfg = Config::default();
        cfg.bars = 18;
        cfg.style = Style::Perimeter;

        // Idle clear (frame = None) must zero every byte.
        renderer
            .render_to_bgra(&cfg, &colors, None, dims, &empty_ripples, &mut bgra)
            .unwrap();
        assert!(bgra.iter().all(|&b| b == 0));

        // 18 is not divisible by 4; changing the 18th band must change rendered output.
        let low = vec![0.0_f32; 18];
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
            .render_to_bgra(&cfg, &colors, Some(&f_low), dims, &empty_ripples, &mut out_low)
            .unwrap();
        renderer
            .render_to_bgra(
                &cfg,
                &colors,
                Some(&f_high),
                dims,
                &empty_ripples,
                &mut out_high,
            )
            .unwrap();
        assert_ne!(out_low, out_high, "18th spectrum band was ignored");

        // Verify exact RGBA -> BGRA channel swap.
        let rgba = [10u8, 20, 30, 200];
        let mut swapped = [0u8; 4];
        copy_rgba_to_bgra(&rgba, &mut swapped);
        assert_eq!(swapped, [30, 20, 10, 200]);
    }

    #[test]
    fn perimeter_corners_are_smooth_and_seam_free_across_diagonals() {
        let mut renderer = SwRenderer::new();
        let colors = Colors::default();
        let dims = SurfaceDimensions::new(320, 180, 1.0, 140.0);
        let pw = dims.physical_w as usize;
        let ph = dims.physical_h as usize;
        let mut bgra = vec![0u8; pw * ph * 4];
        let empty_ripples = [[0.0_f32; 4]; MAX_RIPPLES];

        // Smooth circular wave so adjacent pixels across all 4 corner diagonals must vary smoothly.
        let data: Vec<f32> = (0..72)
            .map(|i| 0.55 + 0.25 * (TAU * i as f32 / 72.0).sin())
            .collect();
        let peaks = vec![0.0_f32; 72];
        let frame = DspFrame {
            data: &data,
            peaks: &peaks,
            idle_time: 1.0,
            beat_energy: 0.4,
        };

        for fade_dir in [FadeDirection::FadeToBase, FadeDirection::Solid] {
            let mut cfg = Config::default();
            cfg.style = Style::Perimeter;
            cfg.fade_direction = fade_dir;
            cfg.bars = 72;
            renderer
                .render_to_bgra(&cfg, &colors, Some(&frame), dims, &empty_ripples, &mut bgra)
                .unwrap();
            assert_premultiplied_valid(&bgra);

            // Check adjacent pixels straddling each of the four 45-degree corner diagonals.
            let sample_pairs = [
                ((14, 15), (15, 14)),                         // Top-left diagonal
                ((pw - 15, 15), (pw - 16, 14)),               // Top-right diagonal
                ((14, ph - 16), (15, ph - 15)),               // Bottom-left diagonal
                ((pw - 15, ph - 16), (pw - 16, ph - 15)),     // Bottom-right diagonal
            ];
            for ((x0, y0), (x1, y1)) in sample_pairs {
                let p0 = &bgra[(y0 * pw + x0) * 4..(y0 * pw + x0) * 4 + 4];
                let p1 = &bgra[(y1 * pw + x1) * 4..(y1 * pw + x1) * 4 + 4];
                let max_diff = (0..4)
                    .map(|c| p0[c].abs_diff(p1[c]))
                    .max()
                    .unwrap_or(0);
                assert!(
                    max_diff <= 16,
                    "sharp corner seam detected for fade={fade_dir:?} between ({x0},{y0})={p0:?} and ({x1},{y1})={p1:?}"
                );
            }
        }
    }

    #[test]
    fn hermite_interpolation_is_monotone_bounded_and_hits_exact_endpoints() {
        let cfg = Config::default();
        let colors = Colors::default();
        let dims = SurfaceDimensions::new(320, 180, 1.0, 120.0);
        let data = [0.0_f32, 0.0, 1.0, 0.0, 0.5];
        let peaks = [0.0_f32; 5];
        let empty_ripples = [[0.0_f32; 4]; MAX_RIPPLES];
        let frame = DspFrame {
            data: &data,
            peaks: &peaks,
            idle_time: 0.0,
            beat_energy: 0.0,
        };
        let ctx = DrawCtx {
            config: &cfg,
            ramp: colors.ramp(),
            frame: &frame,
            dims,
            ripples: &empty_ripples,
            bars: data.len(),
            scale_tf: Transform::identity(),
        };

        assert!((sample_hermite_linear(&ctx, 0.0) - 0.0).abs() < 1e-6);
        assert!((sample_hermite_linear(&ctx, 0.5) - 1.0).abs() < 1e-6);
        assert!((sample_hermite_linear(&ctx, 1.0) - 0.5).abs() < 1e-6);
        assert!(
            (sample_hermite_wrapped(&ctx, 0.0) - sample_hermite_wrapped(&ctx, 1.0)).abs() < 1e-6
        );

        // No negative undershoot or >1.0 overshoot across a sharp isolated impulse.
        for s in 0..=200 {
            let u = s as f32 / 200.0;
            let v = sample_hermite_linear(&ctx, u);
            let vw = sample_hermite_wrapped(&ctx, u);
            assert!(
                (0.0..=1.0).contains(&v),
                "out-of-bounds Hermite value {v} at u={u}"
            );
            assert!(
                (0.0..=1.0).contains(&vw),
                "out-of-bounds wrapped Hermite value {vw} at u={u}"
            );
        }
    }
}
