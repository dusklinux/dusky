// Dusky Waves — Fullscreen-Triangle WGSL Visualizer Shader (16 Styles)
//
// Uniform buffer layout (exact 2,208 bytes, 16-byte aligned throughout):
//   offset    0..16   : u32 style_id, u32 bars, u32 segments_count, u32 packed_modes
//   offset   16..32   : f32 thickness, f32 fade_amount, f32 bloom, f32 inner_glow
//   offset   32..48   : f32 specular_shine, f32 stardust, f32 idle_time, f32 scale_factor
//   offset   48..64   : f32 resolution_x, f32 resolution_y, f32 content_height, f32 beat_energy
//   offset   64..160  : array<vec4<f32>, 6>  ramp   (6 RGBA stops)
//   offset  160..1184 : array<vec4<f32>, 64> data   (256 smoothed spectrum floats)
//   offset 1184..2208 : array<vec4<f32>, 64> peaks  (256 gravity peak-hold floats)
//
// packed_modes bit layout:
//   bits  0..3  : position_id (0 = top, 1 = center, 2 = bottom)
//   bits  4..7  : fade_dir_id (0 = fade_to_base, 1 = fade_to_tip, 2 = solid)
//   bit   8     : shape_rounded
//   bit   9     : peak_caps
//   bit  10     : premultiply_alpha
//   bits 16..23 : ramp_len (1..=6)

const PI: f32 = 3.14159265359;
const TAU: f32 = 6.28318530718;

struct VisualizerUniforms {
    style_id: u32,
    bars: u32,
    segments_count: u32,
    packed_modes: u32,

    thickness: f32,
    fade_amount: f32,
    bloom: f32,
    inner_glow: f32,

    specular_shine: f32,
    stardust: f32,
    idle_time: f32,
    scale_factor: f32,

    resolution_x: f32,
    resolution_y: f32,
    content_height: f32,
    beat_energy: f32,

    ramp: array<vec4<f32>, 6>,
    data: array<vec4<f32>, 64>,
    peaks: array<vec4<f32>, 64>,
};

@group(0) @binding(0)
var<uniform> u: VisualizerUniforms;

struct VertexOut {
    @builtin(position) clip_pos: vec4<f32>,
    @location(0) uv: vec2<f32>,
};

@vertex
fn vs_main(@builtin(vertex_index) idx: u32) -> VertexOut {
    var verts = array<vec2<f32>, 3>(
        vec2<f32>(-1.0, -1.0),
        vec2<f32>(3.0, -1.0),
        vec2<f32>(-1.0, 3.0),
    );
    let p = verts[idx];
    var out: VertexOut;
    out.clip_pos = vec4<f32>(p, 0.0, 1.0);
    // Top-left UV origin matching Wayland surface coordinates.
    out.uv = vec2<f32>(p.x * 0.5 + 0.5, 0.5 - p.y * 0.5);
    return out;
}

// -----------------------------------------------------------------------------
// Unpacking & Math Helpers
// -----------------------------------------------------------------------------

fn position_id() -> u32 {
    return u.packed_modes & 0xFu;
}

fn fade_dir_id() -> u32 {
    return (u.packed_modes >> 4u) & 0xFu;
}

fn flag_shape_rounded() -> bool {
    return (u.packed_modes & (1u << 8u)) != 0u;
}

fn flag_peak_caps() -> bool {
    return (u.packed_modes & (1u << 9u)) != 0u;
}

fn flag_premultiply() -> bool {
    return (u.packed_modes & (1u << 10u)) != 0u;
}

fn ramp_len() -> u32 {
    return clamp((u.packed_modes >> 16u) & 0xFFu, 1u, 6u);
}

fn fmod_pos(x: f32, y: f32) -> f32 {
    return x - y * floor(x / y);
}

fn read_lane(v: vec4<f32>, lane: u32) -> f32 {
    switch (lane) {
        case 0u: { return v.x; }
        case 1u: { return v.y; }
        case 2u: { return v.z; }
        default: { return v.w; }
    }
}

fn read_data(idx: u32) -> f32 {
    let clamped = min(idx, 255u);
    return read_lane(u.data[clamped >> 2u], clamped & 3u);
}

fn read_peak(idx: u32) -> f32 {
    let clamped = min(idx, 255u);
    return read_lane(u.peaks[clamped >> 2u], clamped & 3u);
}

fn style_wraps_spectrum(style: u32) -> bool {
    return style == 5u || style == 6u || style == 9u || style == 10u || style == 11u || style == 13u;
}

fn get_val(i: i32) -> f32 {
    let bars_i = max(1, i32(u.bars));
    if (style_wraps_spectrum(u.style_id)) {
        let wrapped = ((i % bars_i) + bars_i) % bars_i;
        return max(0.0, read_data(u32(wrapped)));
    }
    let clamped = clamp(i, 0, bars_i - 1);
    return max(0.0, read_data(u32(clamped)));
}

// Catmull-Rom cubic interpolation across frequency bins.
fn get_smooth_val(x_norm: f32) -> f32 {
    let f_idx = x_norm * f32(max(1u, u.bars));
    let i = i32(floor(f_idx));
    let t = f_idx - f32(i);

    let p0 = get_val(i - 1);
    let p1 = get_val(i);
    let p2 = get_val(i + 1);
    let p3 = get_val(i + 2);

    let t2 = t * t;
    let t3 = t2 * t;
    return 0.5 * (
        (2.0 * p1)
        + (-p0 + p2) * t
        + (2.0 * p0 - 5.0 * p1 + 4.0 * p2 - p3) * t2
        + (-p0 + 3.0 * p1 - 3.0 * p2 + p3) * t3
    );
}

fn sd_rounded_box(p: vec2<f32>, b: vec2<f32>, r: f32) -> f32 {
    let q = abs(p) - b + vec2<f32>(r);
    return min(max(q.x, q.y), 0.0) + length(max(q, vec2<f32>(0.0))) - r;
}

fn aa_edge(d: f32, w: f32, px: f32) -> f32 {
    let feather = max(px * 1.25, 0.75);
    let e0 = max(0.0, w - feather);
    let e1 = max(e0 + 0.0001, w);
    return 1.0 - smoothstep(e0, e1, d);
}

fn aa_signed(d: f32, px: f32) -> f32 {
    let half_px = max(0.5 * px, 0.35);
    return 1.0 - smoothstep(-half_px, half_px, d);
}

fn sample_ramp(t_in: f32) -> vec4<f32> {
    let len = ramp_len();
    if (len <= 1u) {
        return u.ramp[0];
    }
    let t = clamp(t_in, 0.0, 0.999999);
    let x = t * f32(len - 1u);
    let idx = min(u32(floor(x)), len - 2u);
    let f = x - f32(idx);
    return mix(u.ramp[idx], u.ramp[idx + 1u], f);
}

fn apply_grad(base_col: vec4<f32>, norm_y_in: f32) -> vec4<f32> {
    let norm_y = clamp(norm_y_in, 0.0, 1.0);
    let fade_dir = fade_dir_id();
    let alpha_faded = base_col.a * (1.0 - u.fade_amount);

    if (fade_dir == 2u || u.fade_amount <= 0.0) {
        return base_col;
    }

    if (fade_dir == 0u) {
        // fade_to_base: transparent near base, vivid at tip.
        if (norm_y < 0.45) {
            let t = norm_y / 0.45;
            return vec4<f32>(base_col.rgb, mix(alpha_faded, base_col.a * 0.8, t));
        }
        let t = (norm_y - 0.45) / 0.55;
        return vec4<f32>(base_col.rgb, mix(base_col.a * 0.8, base_col.a, t));
    }

    // fade_to_tip: vivid near base, transparent at tip.
    if (norm_y < 0.55) {
        let t = norm_y / 0.55;
        return vec4<f32>(base_col.rgb, mix(base_col.a, base_col.a * 0.8, t));
    }
    let t = (norm_y - 0.55) / 0.45;
    return vec4<f32>(base_col.rgb, mix(base_col.a * 0.8, alpha_faded, t));
}

fn calc_specular(x: f32, norm_y: f32) -> f32 {
    if (u.specular_shine <= 0.0) {
        return 0.0;
    }
    let sweep = max(0.0, sin(x * 6.0 + u.idle_time * 1.8) * 0.5 + 0.5);
    let glint = pow(sweep, 8.0) * u.specular_shine;
    return glint * (1.0 - norm_y * 0.6);
}

fn calc_stardust(st_pos: vec2<f32>) -> f32 {
    if (u.stardust <= 0.0) {
        return 0.0;
    }
    let st = vec2<f32>(st_pos.x * 45.0, (st_pos.y - u.idle_time * 0.08) * 35.0);
    let ipos = floor(st);
    let fpos = fract(st);
    let rnd = fract(sin(dot(ipos, vec2<f32>(12.9898, 78.233))) * 43758.5453);
    let dist = length(fpos - vec2<f32>(0.5));
    return (1.0 - smoothstep(0.0, 0.16, dist)) * step(0.91, rnd) * u.stardust;
}

fn hash21(p: vec2<f32>) -> f32 {
    return fract(sin(dot(p, vec2<f32>(127.1, 311.7))) * 43758.5453123);
}

fn noise2(p: vec2<f32>) -> f32 {
    let i = floor(p);
    let f = fract(p);
    let s = f * f * (3.0 - 2.0 * f);
    let a = hash21(i);
    let b = hash21(i + vec2<f32>(1.0, 0.0));
    let c = hash21(i + vec2<f32>(0.0, 1.0));
    let d = hash21(i + vec2<f32>(1.0, 1.0));
    return mix(mix(a, b, s.x), mix(c, d, s.x), s.y);
}

fn fbm4(p_in: vec2<f32>) -> f32 {
    var p = p_in;
    var sum = 0.0;
    var amp = 0.5;
    for (var i = 0; i < 4; i = i + 1) {
        sum = sum + amp * noise2(p);
        p = mat2x2<f32>(1.6, 1.2, -1.2, 1.6) * p;
        amp = amp * 0.5;
    }
    return sum;
}

fn apply_inner_effects(
    col_in: vec4<f32>,
    edge_dist: f32,
    spec_x: f32,
    norm_y: f32,
    uv: vec2<f32>,
    rim_scale: f32,
) -> vec4<f32> {
    var col = col_in;
    if (u.inner_glow > 0.0) {
        let rim = exp(-max(0.0, edge_dist) / (rim_scale * u.inner_glow + 0.1)) * u.inner_glow;
        let bright = min(vec3<f32>(1.0), col.rgb * 2.2 + vec3<f32>(0.3));
        col = vec4<f32>(mix(col.rgb, bright, rim * 0.9), col.a);
    }
    if (u.specular_shine > 0.0) {
        let glint = calc_specular(spec_x, norm_y);
        col = vec4<f32>(col.rgb + vec3<f32>(0.95, 0.98, 1.0) * glint, col.a);
    }
    if (u.stardust > 0.0) {
        let spark = calc_stardust(uv);
        col = vec4<f32>(col.rgb + vec3<f32>(0.9, 0.96, 1.0) * spark, col.a);
    }
    return col;
}

fn blend_over(dst: vec4<f32>, src: vec4<f32>) -> vec4<f32> {
    let a = src.a + dst.a * (1.0 - src.a);
    if (a <= 0.0001) {
        return vec4<f32>(0.0);
    }
    let rgb = (src.rgb * src.a + dst.rgb * dst.a * (1.0 - src.a)) / a;
    return vec4<f32>(rgb, a);
}

fn finalize(c_in: vec4<f32>) -> vec4<f32> {
    var c = c_in;
    c.a = clamp(c.a, 0.0, 1.0);
    c = vec4<f32>(clamp(c.rgb, vec3<f32>(0.0), vec3<f32>(1.5)), c.a);
    if (flag_premultiply()) {
        return vec4<f32>(c.rgb * c.a, c.a);
    }
    return c;
}

// -----------------------------------------------------------------------------
// Style 0: Bars (with rounded caps on top/bottom/center + optional peak caps)
// -----------------------------------------------------------------------------

fn render_bars(uv: vec2<f32>, pos: vec2<f32>, px: f32) -> vec4<f32> {
    let bars_f = f32(max(1u, u.bars));
    let bar_full_w = u.resolution_x / bars_f;
    let bar_idx_i = i32(floor(pos.x / bar_full_w));
    if (bar_idx_i < 0 || bar_idx_i >= i32(u.bars)) {
        return vec4<f32>(0.0);
    }
    let bar_idx = u32(bar_idx_i);
    let gap = bar_full_w * (1.0 - u.thickness);
    let bar_w = max(0.5, bar_full_w - gap);
    let local_x = fmod_pos(pos.x, bar_full_w);
    let x_center = gap * 0.5 + bar_w * 0.5;
    let dx_from_center = local_x - x_center;

    let val = max(0.0, read_data(bar_idx));
    let peak = max(0.0, read_peak(bar_idx));
    if (val <= 0.001 && (!flag_peak_caps() || peak <= 0.001)) {
        return vec4<f32>(0.0);
    }

    let base_color = sample_ramp(f32(bar_idx) / max(1.0, bars_f - 1.0));
    let pos_mode = position_id();
    let glow_margin = 22.0 * u.bloom;
    let h_val = val * u.content_height;

    var bar_col = vec4<f32>(0.0);
    if (val > 0.001 && h_val > 0.25) {
        var norm_y: f32;
        var sd: f32;

        if (pos_mode == 0u) {
            norm_y = clamp(pos.y / max(1.0, h_val), 0.0, 1.0);
            if (flag_shape_rounded()) {
                let r = min(bar_w * 0.5, h_val * 0.5);
                // Square base at y = 0, rounded tip at y = h_val.
                let ext_h = h_val + r;
                let p_box = vec2<f32>(dx_from_center, pos.y - (h_val - ext_h * 0.5));
                sd = max(sd_rounded_box(p_box, vec2<f32>(bar_w * 0.5, ext_h * 0.5), r), -pos.y);
            } else {
                let p_box = vec2<f32>(dx_from_center, pos.y - h_val * 0.5);
                sd = sd_rounded_box(p_box, vec2<f32>(bar_w * 0.5, h_val * 0.5), 0.0);
            }
        } else if (pos_mode == 2u) {
            norm_y = clamp((u.resolution_y - pos.y) / max(1.0, h_val), 0.0, 1.0);
            let y_top = u.resolution_y - h_val;
            if (flag_shape_rounded()) {
                let r = min(bar_w * 0.5, h_val * 0.5);
                let ext_h = h_val + r;
                let p_box = vec2<f32>(dx_from_center, pos.y - (y_top + ext_h * 0.5));
                sd = max(
                    sd_rounded_box(p_box, vec2<f32>(bar_w * 0.5, ext_h * 0.5), r),
                    pos.y - u.resolution_y,
                );
            } else {
                let p_box = vec2<f32>(dx_from_center, pos.y - (u.resolution_y - h_val * 0.5));
                sd = sd_rounded_box(p_box, vec2<f32>(bar_w * 0.5, h_val * 0.5), 0.0);
            }
        } else {
            // Center mode: symmetric vertical pill with rounded top AND bottom caps.
            let half_h = h_val * 0.5;
            norm_y = clamp(abs(pos.y - u.resolution_y * 0.5) / max(1.0, half_h), 0.0, 1.0);
            let r = select(0.0, min(bar_w * 0.5, half_h), flag_shape_rounded());
            let p_box = vec2<f32>(dx_from_center, pos.y - u.resolution_y * 0.5);
            sd = sd_rounded_box(p_box, vec2<f32>(bar_w * 0.5, half_h), r);
        }

        if (sd <= glow_margin) {
            if (sd > 0.5 * px) {
                let halo = exp(-sd / (5.5 * u.bloom + 0.1)) * u.bloom * 0.95;
                bar_col = vec4<f32>(base_color.rgb * (1.0 + 0.5 * u.bloom), base_color.a * halo);
            } else {
                var body = apply_grad(base_color, norm_y);
                body = apply_inner_effects(body, -sd, uv.x, norm_y, uv, 8.0);
                body.a = body.a * aa_signed(sd, px);
                if (sd > -0.5 * px && u.bloom > 0.0) {
                    let halo = exp(-max(0.0, sd) / (5.5 * u.bloom + 0.1)) * u.bloom * 0.95;
                    let halo_col = vec4<f32>(base_color.rgb * (1.0 + 0.5 * u.bloom), base_color.a * halo);
                    bar_col = blend_over(halo_col, body);
                } else {
                    bar_col = body;
                }
            }
        }
    }

    // Optional gravity peak-hold cap.
    if (flag_peak_caps() && peak > 0.001) {
        let cap_h = clamp(u.thickness * 3.5 + 1.5, 2.0, 5.0);
        let cap_r = select(0.0, min(bar_w * 0.5, cap_h * 0.5), flag_shape_rounded());
        let p_h = peak * u.content_height;

        var cap_sd: f32;
        if (pos_mode == 0u) {
            cap_sd = sd_rounded_box(
                vec2<f32>(dx_from_center, pos.y - p_h),
                vec2<f32>(bar_w * 0.5, cap_h * 0.5),
                cap_r,
            );
        } else if (pos_mode == 2u) {
            cap_sd = sd_rounded_box(
                vec2<f32>(dx_from_center, pos.y - (u.resolution_y - p_h)),
                vec2<f32>(bar_w * 0.5, cap_h * 0.5),
                cap_r,
            );
        } else {
            let cy = u.resolution_y * 0.5;
            let dy = abs(pos.y - cy) - p_h * 0.5;
            cap_sd = sd_rounded_box(
                vec2<f32>(dx_from_center, dy),
                vec2<f32>(bar_w * 0.5, cap_h * 0.5),
                cap_r,
            );
        }

        let cap_glow_margin = 10.0 * u.bloom + px;
        if (cap_sd <= cap_glow_margin) {
            let cap_rgb = mix(base_color.rgb, vec3<f32>(1.0), 0.55);
            if (cap_sd <= 0.5 * px) {
                let cap_col = vec4<f32>(cap_rgb, base_color.a * aa_signed(cap_sd, px));
                bar_col = blend_over(bar_col, cap_col);
            } else if (u.bloom > 0.0) {
                let halo = exp(-cap_sd / (3.5 * u.bloom + 0.1)) * u.bloom * 0.7;
                bar_col = blend_over(bar_col, vec4<f32>(cap_rgb, base_color.a * halo));
            }
        }
    }

    return bar_col;
}

// -----------------------------------------------------------------------------
// Style 1: Segments (LED blocks + optional rounded cells + optional peak cap)
// -----------------------------------------------------------------------------

fn render_segments(pos: vec2<f32>, px: f32) -> vec4<f32> {
    let bars_f = f32(max(1u, u.bars));
    let bar_full_w = u.resolution_x / bars_f;
    let bar_idx_i = i32(floor(pos.x / bar_full_w));
    if (bar_idx_i < 0 || bar_idx_i >= i32(u.bars)) {
        return vec4<f32>(0.0);
    }
    let bar_idx = u32(bar_idx_i);
    let gap = bar_full_w * (1.0 - u.thickness);
    let bar_w = max(0.5, bar_full_w - gap);
    let local_x = fmod_pos(pos.x, bar_full_w);
    if (local_x < gap * 0.5 || local_x > gap * 0.5 + bar_w) {
        return vec4<f32>(0.0);
    }

    let val = max(0.0, read_data(bar_idx));
    let peak = max(0.0, read_peak(bar_idx));
    if (val <= 0.001 && (!flag_peak_caps() || peak <= 0.001)) {
        return vec4<f32>(0.0);
    }

    let seg_n = max(1u, u.segments_count);
    let seg_f = f32(seg_n);
    let pitch = u.content_height / seg_f;
    let seg_gap = max(1.5, pitch * 0.26);
    let cell_h = max(2.0, pitch - seg_gap);

    let lit_cells = i32(ceil(val * seg_f));
    let peak_cell = i32(ceil(peak * seg_f)) - 1;
    let pos_mode = position_id();

    var cell_idx: i32;
    var local_y: f32;
    if (pos_mode == 0u) {
        cell_idx = i32(floor(pos.y / pitch));
        local_y = fmod_pos(pos.y, pitch);
    } else if (pos_mode == 2u) {
        let from_bot = u.resolution_y - pos.y;
        cell_idx = i32(floor(from_bot / pitch));
        local_y = fmod_pos(from_bot, pitch);
    } else {
        let from_mid = abs(pos.y - u.resolution_y * 0.5) * 2.0;
        cell_idx = i32(floor(from_mid / pitch));
        local_y = fmod_pos(from_mid, pitch);
    }

    if (cell_idx < 0 || cell_idx >= i32(seg_n)) {
        return vec4<f32>(0.0);
    }

    let is_lit = cell_idx < lit_cells;
    let is_peak_cell = flag_peak_caps() && peak > 0.001 && cell_idx == peak_cell && !is_lit;
    if (!is_lit && !is_peak_cell) {
        return vec4<f32>(0.0);
    }

    if (local_y < seg_gap * 0.5 || local_y > seg_gap * 0.5 + cell_h) {
        return vec4<f32>(0.0);
    }

    let base_color = sample_ramp(f32(bar_idx) / max(1.0, bars_f - 1.0));
    var color: vec4<f32>;
    if (is_peak_cell) {
        color = vec4<f32>(mix(base_color.rgb, vec3<f32>(1.0), 0.55), base_color.a);
    } else {
        let intensity = 0.4 + 0.6 * (f32(cell_idx) / max(1.0, f32(lit_cells - 1)));
        let norm_y = clamp((f32(cell_idx) + 0.5) / max(1.0, f32(lit_cells)), 0.0, 1.0);
        let grad = apply_grad(base_color, norm_y);
        color = vec4<f32>(grad.rgb * (1.0 + 0.25 * u.bloom), grad.a * intensity);
    }

    if (flag_shape_rounded()) {
        let center = vec2<f32>(gap * 0.5 + bar_w * 0.5, seg_gap * 0.5 + cell_h * 0.5);
        let box_half = vec2<f32>(max(0.5, bar_w * 0.5 - 0.5), max(0.5, cell_h * 0.5 - 0.5));
        let radius = min(min(cell_h, bar_w) * 0.35, min(box_half.x, box_half.y));
        let d = sd_rounded_box(vec2<f32>(local_x, local_y) - center, box_half, radius);
        if (d > 0.5 * px) {
            return vec4<f32>(0.0);
        }
        color.a = color.a * aa_signed(d, px);
    }

    return color;
}

// -----------------------------------------------------------------------------
// Style 2: Dots (floating glowing orbs)
// -----------------------------------------------------------------------------

fn render_dots(pos: vec2<f32>, px: f32) -> vec4<f32> {
    let bars_f = f32(max(1u, u.bars));
    let bar_full_w = u.resolution_x / bars_f;
    let bar_idx_i = i32(floor(pos.x / bar_full_w));
    if (bar_idx_i < 0 || bar_idx_i >= i32(u.bars)) {
        return vec4<f32>(0.0);
    }
    let bar_idx = u32(bar_idx_i);
    let val = max(0.0, read_data(bar_idx));
    if (val <= 0.001) {
        return vec4<f32>(0.0);
    }

    let gap = bar_full_w * (1.0 - u.thickness);
    let bar_w = max(1.0, bar_full_w - gap);
    let center_x = f32(bar_idx) * bar_full_w + gap * 0.5 + bar_w * 0.5;
    let pos_mode = position_id();

    var center_y: f32;
    if (pos_mode == 0u) {
        center_y = val * u.content_height;
    } else if (pos_mode == 2u) {
        center_y = u.resolution_y - val * u.content_height;
    } else {
        center_y = u.resolution_y * 0.5 - val * u.content_height * 0.5;
    }

    let radius = max(1.0, bar_w * 0.5);
    let d = length(pos - vec2<f32>(center_x, center_y));
    let glow_margin = 14.0 * u.bloom;
    if (d > radius + glow_margin) {
        return vec4<f32>(0.0);
    }

    let base_color = sample_ramp(f32(bar_idx) / max(1.0, bars_f - 1.0));
    if (d > radius) {
        let halo = exp(-(d - radius) / (4.5 * u.bloom + 0.1)) * u.bloom * 0.85;
        return vec4<f32>(base_color.rgb * (1.0 + 0.4 * u.bloom), base_color.a * halo);
    }

    let alpha = base_color.a * aa_edge(d, radius, px);
    return vec4<f32>(base_color.rgb, alpha);
}

// -----------------------------------------------------------------------------
// Styles 3 & 4: Wave (filled Catmull-Rom) and Line (smooth glowing trace)
// -----------------------------------------------------------------------------

fn render_wave_or_line(uv: vec2<f32>, pos: vec2<f32>, px: f32) -> vec4<f32> {
    let val = max(0.0, get_smooth_val(uv.x));
    let color = sample_ramp(uv.x);
    let pos_mode = position_id();

    var curve_y: f32;
    var norm_y: f32;
    if (pos_mode == 0u) {
        curve_y = val * u.content_height;
        norm_y = clamp(pos.y / max(1.0, curve_y), 0.0, 1.0);
    } else if (pos_mode == 2u) {
        curve_y = u.resolution_y - val * u.content_height;
        norm_y = clamp((u.resolution_y - pos.y) / max(1.0, val * u.content_height), 0.0, 1.0);
    } else {
        let half_h = val * u.content_height * 0.5;
        curve_y = u.resolution_y * 0.5 - half_h;
        norm_y = clamp(abs(pos.y - u.resolution_y * 0.5) / max(1.0, half_h), 0.0, 1.0);
    }

    // Style 3: Filled Wave
    if (u.style_id == 3u) {
        var d_outside: f32;
        if (pos_mode == 0u) {
            d_outside = pos.y - curve_y;
        } else if (pos_mode == 2u) {
            d_outside = curve_y - pos.y;
        } else {
            d_outside = abs(pos.y - u.resolution_y * 0.5) - val * u.content_height * 0.5;
        }

        let glow_margin = 28.0 * u.bloom;
        if (d_outside > glow_margin) {
            return vec4<f32>(0.0);
        }

        if (d_outside > 0.0) {
            let halo = exp(-d_outside / (7.0 * u.bloom + 0.1)) * u.bloom * 0.95;
            return vec4<f32>(color.rgb * (1.0 + 0.5 * u.bloom), color.a * halo);
        }

        var out_col = apply_grad(color, norm_y);
        out_col = apply_inner_effects(out_col, -d_outside, uv.x, norm_y, uv, 10.0);
        return out_col;
    }

    // Style 4: Smooth Glowing Line
    let lw = u.thickness * 5.0 + 1.0;
    let d = abs(pos.y - curve_y);
    let glow_margin = 16.0 * u.bloom;
    if (d > lw + glow_margin) {
        return vec4<f32>(0.0);
    }
    if (d > lw) {
        let halo = exp(-(d - lw) / (5.0 * u.bloom + 0.1)) * u.bloom * 0.8;
        return vec4<f32>(color.rgb * (1.0 + 0.4 * u.bloom), color.a * halo);
    }
    let alpha = color.a * aa_edge(d, lw, px);
    return vec4<f32>(color.rgb, alpha);
}

// -----------------------------------------------------------------------------
// Styles 5 & 6: Radial (pulsing ring + bars + peak caps) & Circle (liquid blob)
// -----------------------------------------------------------------------------

fn render_radial_or_circle(pos: vec2<f32>, px: f32) -> vec4<f32> {
    let min_dim = min(u.resolution_x, u.resolution_y);
    let max_len = u.content_height * 0.45;
    var ring_r = min(min_dim * 0.12, max_len * 0.6);

    let center = vec2<f32>(u.resolution_x * 0.5, u.resolution_y * 0.5);
    let d_vec = pos - center;
    let dist = length(d_vec);

    let ang = fmod_pos(atan2(d_vec.y, d_vec.x) + TAU, TAU);
    let norm_idx = fmod_pos((ang - PI * 0.5 + TAU) / TAU, 1.0);
    let bars_f = f32(max(1u, u.bars));
    let bar_idx = min(u32(floor(norm_idx * bars_f)), max(1u, u.bars) - 1u);
    let val = max(0.0, read_data(bar_idx));
    let peak = max(0.0, read_peak(bar_idx));
    let base_color = sample_ramp(f32(bar_idx) / max(1.0, bars_f - 1.0));

    if (u.style_id == 5u) {
        ring_r = ring_r * (1.0 + 0.25 * u.beat_energy);

        let arc_full_w = (TAU * ring_r) / bars_f;
        let gap = arc_full_w * (1.0 - u.thickness);
        let bar_w = max(1.0, arc_full_w - gap);
        let bar_h = max(2.0, max_len * val);

        let ang_center = ((f32(bar_idx) + 0.5) / bars_f) * TAU + PI * 0.5;
        let dir = vec2<f32>(cos(ang_center), sin(ang_center));
        let radial_y = dot(d_vec, dir) - ring_r;
        let tangent_x = dot(d_vec, vec2<f32>(-dir.y, dir.x));

        let r_cap = select(0.0, min(bar_w * 0.5, bar_h * 0.5), flag_shape_rounded());
        let bar_sd = sd_rounded_box(
            vec2<f32>(tangent_x, radial_y - bar_h * 0.5),
            vec2<f32>(bar_w * 0.5, bar_h * 0.5),
            r_cap,
        );

        let ring_d = abs(dist - ring_r);
        let ring_aa = 1.0 - smoothstep(0.0, max(2.0, 2.0 * px), ring_d);
        var out_col = vec4<f32>(0.0);

        if (ring_aa > 0.001) {
            out_col = vec4<f32>(u.ramp[0].rgb, u.ramp[0].a * ring_aa * 0.6);
        }

        let glow_margin = 14.0 * u.bloom;
        if (bar_sd <= 0.5 * px) {
            var bcol = apply_grad(base_color, clamp(radial_y / max(1.0, bar_h), 0.0, 1.0));
            bcol.a = bcol.a * aa_signed(bar_sd, px);
            if (ring_d <= 2.0) {
                bcol = vec4<f32>(mix(bcol.rgb, u.ramp[0].rgb, ring_aa * 0.5), bcol.a);
            }
            out_col = blend_over(out_col, bcol);
        } else if (u.bloom > 0.0 && bar_sd <= glow_margin) {
            let halo = exp(-bar_sd / (4.5 * u.bloom + 0.1)) * u.bloom * 0.75;
            out_col = blend_over(
                out_col,
                vec4<f32>(base_color.rgb * (1.0 + 0.4 * u.bloom), base_color.a * halo),
            );
        }

        if (flag_peak_caps() && peak > 0.001) {
            let peak_h = max(2.0, max_len * peak);
            let cap_thick = 3.0;
            let cap_sd = sd_rounded_box(
                vec2<f32>(tangent_x, radial_y - peak_h),
                vec2<f32>(bar_w * 0.5, cap_thick * 0.5),
                select(0.0, min(bar_w * 0.5, cap_thick * 0.5), flag_shape_rounded()),
            );
            if (cap_sd <= 0.5 * px) {
                let cap_rgb = mix(base_color.rgb, vec3<f32>(1.0), 0.55);
                out_col = blend_over(out_col, vec4<f32>(cap_rgb, base_color.a * aa_signed(cap_sd, px)));
            }
        }

        return out_col;
    }

    // Style 6: Smooth Liquid Circle
    let target_r = ring_r + max_len * max(0.0, get_smooth_val(norm_idx));
    let glow_margin = 20.0 * u.bloom;
    if (dist > target_r + glow_margin) {
        return vec4<f32>(0.0);
    }

    let span = ring_r + max_len;
    let smooth_color = sample_ramp(clamp((pos.x - (center.x - span)) / max(1.0, 2.0 * span), 0.0, 1.0));

    if (dist > target_r) {
        let halo = exp(-(dist - target_r) / (6.0 * u.bloom + 0.1)) * u.bloom * 0.9;
        return vec4<f32>(smooth_color.rgb * (1.0 + 0.5 * u.bloom), smooth_color.a * halo);
    }

    var out_color = apply_grad(
        smooth_color,
        clamp((dist - ring_r) / max(1.0, target_r - ring_r), 0.0, 1.0),
    );
    let edge_d = target_r - dist;
    let glow = (1.0 - smoothstep(0.0, 3.0, edge_d)) * (0.25 + 0.75 * u.bloom);
    out_color = vec4<f32>(
        mix(out_color.rgb, min(vec3<f32>(1.0), smooth_color.rgb * (1.0 + 0.5 * u.bloom)), glow),
        out_color.a * smoothstep(0.0, max(1.5, 1.5 * px), edge_d),
    );
    return out_color;
}

// -----------------------------------------------------------------------------
// Style 7: Spectrum Oscilloscope Dual-Beam Interference
// -----------------------------------------------------------------------------

fn render_spectrum(uv: vec2<f32>, pos: vec2<f32>) -> vec4<f32> {
    let val1 = max(0.0, get_smooth_val(uv.x));
    let val2 = max(0.0, get_smooth_val(uv.x + 0.04 * sin(u.idle_time * 2.0)));
    let color = sample_ramp(uv.x);
    let pos_mode = position_id();

    var curve_y1: f32;
    var curve_y2: f32;
    if (pos_mode == 0u) {
        curve_y1 = val1 * u.content_height;
        curve_y2 = val2 * u.content_height * 0.85;
    } else if (pos_mode == 2u) {
        curve_y1 = u.resolution_y - val1 * u.content_height;
        curve_y2 = u.resolution_y - val2 * u.content_height * 0.85;
    } else {
        curve_y1 = u.resolution_y * 0.5 - val1 * u.content_height * 0.5;
        curve_y2 = u.resolution_y * 0.5 + val2 * u.content_height * 0.5;
    }

    let d1 = abs(pos.y - curve_y1);
    let d2 = abs(pos.y - curve_y2);
    let beam_w = 3.0 + u.thickness * 2.5;
    let beam1 = exp(-d1 / beam_w);
    let beam2 = exp(-d2 / beam_w);
    let interference = beam1 * beam2 * 2.5;

    let rgb = color.rgb * (beam1 + beam2) + vec3<f32>(0.3, 0.8, 1.0) * interference;
    let alpha = clamp(beam1 + beam2 + interference, 0.0, 1.0) * color.a;
    if (alpha < 0.01) {
        return vec4<f32>(0.0);
    }
    return vec4<f32>(rgb, alpha);
}

// -----------------------------------------------------------------------------
// Style 8: Aurora Plasma Ribbon
// -----------------------------------------------------------------------------

fn render_aurora(uv: vec2<f32>, pos: vec2<f32>) -> vec4<f32> {
    let val = max(0.0, get_smooth_val(uv.x));
    let color = sample_ramp(uv.x);
    let pos_mode = position_id();

    let wave1 = sin(uv.x * 12.0 + u.idle_time * 2.5) * 15.0 * val;
    let wave2 = cos(uv.x * 20.0 - u.idle_time * 1.8) * 10.0 * val;

    var target_y: f32;
    if (pos_mode == 0u) {
        target_y = val * u.content_height + wave1;
    } else if (pos_mode == 2u) {
        target_y = u.resolution_y - val * u.content_height - wave1;
    } else {
        target_y = u.resolution_y * 0.5 + wave1 + wave2;
    }

    let dist = abs(pos.y - target_y);
    let ribbon_width = 18.0 * (1.0 + val);
    if (dist > ribbon_width * 2.2) {
        return vec4<f32>(0.0);
    }

    let plasma = exp(-dist / (ribbon_width * 0.5)) * (0.8 + 0.4 * sin(uv.x * 30.0 + u.idle_time * 4.0));
    let aurora_rgb = mix(color.rgb, vec3<f32>(0.3, 1.0, 0.8), sin(uv.x * 6.0 + u.idle_time) * 0.5 + 0.5);
    return vec4<f32>(aurora_rgb * (1.0 + plasma), color.a * plasma);
}

// -----------------------------------------------------------------------------
// Style 9: Psychedelic Infinite Wormhole (Fullscreen)
// -----------------------------------------------------------------------------

fn render_psychedelic(pos: vec2<f32>) -> vec4<f32> {
    let c = vec2<f32>(u.resolution_x * 0.5, u.resolution_y * 0.5);
    let min_dim = max(1.0, min(u.resolution_x, u.resolution_y));
    let d = (pos - c) / min_dim;
    let dist = length(d);
    let max_radius = (u.content_height / max(1.0, u.resolution_y)) * 0.55;
    if (dist > max_radius || dist < 0.001) {
        return vec4<f32>(0.0);
    }

    let angle = atan2(d.y, d.x);
    let norm_d = dist / max(0.001, max_radius);
    let z = 0.3 / (norm_d + 0.04) + u.idle_time * 1.5;

    let norm_angle = fmod_pos((angle + PI) / TAU, 1.0);
    let bars_f = f32(max(1u, u.bars));
    let bar_idx = min(u32(floor(norm_angle * bars_f)), max(1u, u.bars) - 1u);
    let val = max(0.0, read_data(bar_idx));

    let twist = angle + sin(z * 2.0 + val * 4.0) * 0.5;
    let pattern = sin(twist * 8.0) * sin(z * 10.0 - val * 8.0);
    let rings = sin(z * 18.0);
    let trip = clamp((pattern + rings) * 0.5 + val * 0.7, 0.0, 1.0);

    let col1 = 0.5 + 0.5 * cos(vec3<f32>(z * 0.8) + vec3<f32>(0.0, 2.0, 4.0));
    let col2 = 0.5 + 0.5 * sin(vec3<f32>(angle * 3.0 + u.idle_time * 2.0) + vec3<f32>(4.0, 2.0, 0.0));
    let trippy_rgb = mix(col1, col2, 0.5) * (1.2 + trip * 1.5);
    let alpha = smoothstep(0.1, 0.4, trip) * (1.0 - smoothstep(0.75, 1.0, norm_d)) * sample_ramp(norm_angle).a;
    return vec4<f32>(trippy_rgb, alpha);
}

// -----------------------------------------------------------------------------
// Style 10: Liquid Glass Kaleidoscope (Fullscreen)
// -----------------------------------------------------------------------------

fn render_kaleidoscope(pos: vec2<f32>) -> vec4<f32> {
    let c = vec2<f32>(u.resolution_x * 0.5, u.resolution_y * 0.5);
    let min_dim = max(1.0, min(u.resolution_x, u.resolution_y));
    let d = (pos - c) / min_dim;
    let dist = length(d);
    let max_radius = (u.content_height / max(1.0, u.resolution_y)) * 0.55;
    if (dist > max_radius || dist < 0.001) {
        return vec4<f32>(0.0);
    }

    let angle = atan2(d.y, d.x);
    let norm_d = dist / max(0.001, max_radius);
    let folds = 8.0;
    let segment_angle = TAU / folds;
    let rot_angle = angle + u.idle_time * 0.15;
    let k_angle = abs(fmod_pos(rot_angle, segment_angle) - segment_angle * 0.5);

    let k_uv = vec2<f32>(cos(k_angle), sin(k_angle)) * norm_d;
    let norm_idx = fmod_pos((atan2(k_uv.y, k_uv.x) + PI) / TAU, 1.0);
    let bars_f = f32(max(1u, u.bars));
    let bar_idx = min(u32(floor(norm_idx * bars_f)), max(1u, u.bars) - 1u);
    let val = max(0.0, read_data(bar_idx));

    let spoke = sin(k_angle * 10.0 + u.idle_time * 0.8);
    let ring = sin(norm_d * 18.0 - u.idle_time * 1.2 - val * 6.0 + spoke * 0.5);
    let mandala = clamp(ring * 0.5 + 0.5 + val * 0.5, 0.0, 1.0);

    let base_color = sample_ramp(norm_idx);
    let final_rgb = mix(base_color.rgb, vec3<f32>(1.0, 0.95, 0.8), mandala * 0.4) * (0.8 + mandala * 0.7);
    let alpha = smoothstep(0.15, 0.4, mandala) * (1.0 - smoothstep(0.8, 1.0, norm_d)) * base_color.a;
    return vec4<f32>(final_rgb, alpha);
}

// -----------------------------------------------------------------------------
// Style 11: Nebula — Audio-Reactive Domain-Warped Plasma Cloud (Fullscreen)
// -----------------------------------------------------------------------------

fn render_nebula(uv: vec2<f32>, pos: vec2<f32>) -> vec4<f32> {
    let c = vec2<f32>(u.resolution_x * 0.5, u.resolution_y * 0.5);
    let min_dim = max(1.0, min(u.resolution_x, u.resolution_y));
    let d = (pos - c) / min_dim;
    let dist = length(d);
    let max_radius = (u.content_height / max(1.0, u.resolution_y)) * 0.65;
    if (dist > max_radius) {
        return vec4<f32>(0.0);
    }

    let norm_d = dist / max(0.001, max_radius);
    let angle = atan2(d.y, d.x);
    let norm_ang = fmod_pos((angle + PI) / TAU, 1.0);
    let spec = max(0.0, get_smooth_val(norm_ang));

    let p = d * 4.5;
    let t = u.idle_time * 0.28;
    let warp = vec2<f32>(
        fbm4(p + vec2<f32>(t, -t * 0.7)),
        fbm4(p + vec2<f32>(-t * 0.6, t * 0.9) + vec2<f32>(5.2, 1.3)),
    );
    let cloud = fbm4(p + warp * (1.6 + u.beat_energy * 1.4) + vec2<f32>(0.0, -t * 0.4));
    let filament = pow(clamp(cloud * 1.35 + spec * 0.55, 0.0, 1.0), 1.6);

    let col_a = sample_ramp(fmod_pos(norm_ang + warp.x * 0.25, 1.0));
    let col_b = sample_ramp(clamp(cloud, 0.0, 1.0));
    var rgb = mix(col_a.rgb, col_b.rgb, 0.55) * (0.85 + filament * (0.9 + u.bloom * 0.7));
    rgb = rgb + vec3<f32>(0.9, 0.95, 1.0) * calc_stardust(uv) * (1.0 - norm_d * 0.6);

    let radial_mask = 1.0 - smoothstep(0.45, 1.0, norm_d);
    let energy = clamp(0.35 + spec * 0.7 + u.beat_energy * 0.45, 0.0, 1.0);
    let alpha = smoothstep(0.18, 0.75, filament) * radial_mask * energy * col_a.a;
    if (alpha < 0.01) {
        return vec4<f32>(0.0);
    }
    return vec4<f32>(rgb, alpha);
}

// -----------------------------------------------------------------------------
// Style 12: Electric Lightning & Thunder Arcs
// -----------------------------------------------------------------------------

fn render_lightning(uv: vec2<f32>, pos: vec2<f32>) -> vec4<f32> {
    let val = max(0.0, get_smooth_val(uv.x));
    let color = sample_ramp(uv.x);
    let pos_mode = position_id();

    let hash1 = fract(sin(uv.x * 147.3 + floor(u.idle_time * 24.0)) * 43758.5453) - 0.5;
    let hash2 = sin(uv.x * 80.0 + u.idle_time * 35.0);
    let jagged = (hash1 * 28.0 + hash2 * 12.0) * (0.2 + 0.8 * val);

    var curve_y: f32;
    if (pos_mode == 0u) {
        curve_y = val * u.content_height + jagged;
    } else if (pos_mode == 2u) {
        curve_y = u.resolution_y - val * u.content_height - jagged;
    } else {
        curve_y = u.resolution_y * 0.5 + jagged;
    }

    let dist = abs(pos.y - curve_y);
    let lw = u.thickness * 3.0 + 1.0;
    let core = exp(-dist / lw);
    let aura = exp(-dist / (14.0 + 18.0 * val)) * (0.6 + 0.4 * sin(u.idle_time * 25.0 + uv.x * 10.0));

    let branch_hash = fract(sin(uv.x * 215.1 + floor(u.idle_time * 18.0)) * 39142.1) - 0.5;
    let branch_dist = abs(pos.y - (curve_y + branch_hash * 60.0 * val));
    let branch = exp(-branch_dist / 2.5) * step(0.4, val) * 0.6;

    let total_energy = clamp(core * 1.4 + aura * 0.8 + branch, 0.0, 1.0);
    if (total_energy < 0.01) {
        return vec4<f32>(0.0);
    }

    var electric_rgb = mix(color.rgb, vec3<f32>(0.4, 0.8, 1.0), 0.6);
    electric_rgb = mix(electric_rgb, vec3<f32>(1.0), core * 0.8);
    return vec4<f32>(electric_rgb, total_energy * color.a);
}

// -----------------------------------------------------------------------------
// Style 13: 4-Side Screen Perimeter Frame (Fullscreen)
// -----------------------------------------------------------------------------

fn render_perimeter(uv: vec2<f32>, pos: vec2<f32>) -> vec4<f32> {
    let d_top = pos.y;
    let d_bottom = u.resolution_y - pos.y;
    let d_left = pos.x;
    let d_right = u.resolution_x - pos.x;
    let min_edge = min(min(d_top, d_bottom), min(d_left, d_right));

    var perim_t: f32;
    if (min_edge == d_top) {
        perim_t = (pos.x / max(1.0, u.resolution_x)) * 0.25;
    } else if (min_edge == d_right) {
        perim_t = 0.25 + (pos.y / max(1.0, u.resolution_y)) * 0.25;
    } else if (min_edge == d_bottom) {
        perim_t = 0.50 + ((u.resolution_x - pos.x) / max(1.0, u.resolution_x)) * 0.25;
    } else {
        perim_t = 0.75 + ((u.resolution_y - pos.y) / max(1.0, u.resolution_y)) * 0.25;
    }

    let val = max(0.0, get_smooth_val(perim_t));
    let color = sample_ramp(perim_t);
    let max_depth = u.content_height * 0.45 * val + 4.0;
    let glow_margin = 28.0 * u.bloom;

    if (min_edge > max_depth + glow_margin) {
        return vec4<f32>(0.0);
    }
    if (min_edge > max_depth) {
        let halo_dist = min_edge - max_depth;
        let halo = exp(-halo_dist / (7.0 * u.bloom + 0.1)) * u.bloom * 0.95;
        return vec4<f32>(color.rgb * (1.0 + 0.5 * u.bloom), color.a * halo);
    }

    let norm_y = clamp(min_edge / max(1.0, max_depth), 0.0, 1.0);
    var out_col = apply_grad(color, norm_y);
    out_col = apply_inner_effects(out_col, max_depth - min_edge, perim_t, norm_y, uv, 10.0);
    return out_col;
}

// -----------------------------------------------------------------------------
// Style 14: Monitor — Dedicated CRT Phosphor Oscilloscope
// -----------------------------------------------------------------------------

fn render_monitor(uv: vec2<f32>, pos: vec2<f32>) -> vec4<f32> {
    let val = max(0.0, get_smooth_val(uv.x));
    let color = sample_ramp(uv.x);
    let pos_mode = position_id();

    var base_y: f32;
    var curve_y: f32;
    if (pos_mode == 0u) {
        base_y = 2.0;
        curve_y = val * u.content_height;
    } else if (pos_mode == 2u) {
        base_y = u.resolution_y - 2.0;
        curve_y = u.resolution_y - val * u.content_height;
    } else {
        base_y = u.resolution_y * 0.5;
        let osc = sin(uv.x * TAU * 3.0 + u.idle_time * 3.0);
        curve_y = base_y - (val * 0.7 + val * 0.3 * osc) * u.content_height * 0.48;
    }

    let d = abs(pos.y - curve_y);
    let beam_w = u.thickness * 3.2 + 1.0;
    let core = exp(-d / beam_w);
    let phosphor = exp(-d / (10.0 + 18.0 * u.bloom)) * (0.45 + 0.55 * u.bloom);

    // Subtle CRT horizontal scanline modulation and faint baseline graticule.
    let scanline = 0.86 + 0.14 * sin(pos.y * PI);
    let baseline = exp(-abs(pos.y - base_y) / 1.4) * 0.22;
    let grid_x = step(0.96, fract(uv.x * 16.0)) * baseline * 1.4;

    let energy = clamp(core * 1.15 + phosphor * 0.75 + baseline + grid_x, 0.0, 1.0) * scanline;
    if (energy < 0.01) {
        return vec4<f32>(0.0);
    }

    let hot_core = mix(color.rgb, vec3<f32>(1.0, 1.0, 0.96), core * 0.72);
    return vec4<f32>(hot_core * (1.0 + 0.35 * u.bloom), energy * color.a);
}

// -----------------------------------------------------------------------------
// Style 15: Horizon — Dual-Layer Synthwave / Water Reflection Wave
// -----------------------------------------------------------------------------

fn render_horizon(uv: vec2<f32>, pos: vec2<f32>) -> vec4<f32> {
    let val = max(0.0, get_smooth_val(uv.x));
    let color = sample_ramp(uv.x);
    let pos_mode = position_id();

    var horizon_y: f32;
    var upper_span: f32;
    var lower_span: f32;
    if (pos_mode == 0u) {
        horizon_y = u.content_height * 0.58;
        upper_span = u.content_height * 0.55;
        lower_span = u.content_height * 0.40;
    } else if (pos_mode == 2u) {
        horizon_y = u.resolution_y - u.content_height * 0.42;
        upper_span = u.content_height * 0.55;
        lower_span = u.content_height * 0.40;
    } else {
        horizon_y = u.resolution_y * 0.5;
        upper_span = u.content_height * 0.48;
        lower_span = u.content_height * 0.42;
    }

    let glow_margin = 22.0 * u.bloom;
    let dy = pos.y - horizon_y;

    // Bright horizon hairline.
    let line_alpha = exp(-abs(dy) / 1.8) * 0.55 * color.a;
    var accum = vec4<f32>(mix(color.rgb, vec3<f32>(1.0), 0.45), line_alpha);

    if (dy <= 0.0) {
        // Upper sky wave.
        let h_up = val * upper_span;
        let dist_up = -dy;
        let d_out = dist_up - h_up;
        if (d_out <= glow_margin) {
            if (d_out > 0.0) {
                let halo = exp(-d_out / (6.5 * u.bloom + 0.1)) * u.bloom * 0.9;
                accum = blend_over(accum, vec4<f32>(color.rgb * (1.0 + 0.5 * u.bloom), color.a * halo));
            } else {
                let norm_y = clamp(dist_up / max(1.0, h_up), 0.0, 1.0);
                var sky = apply_grad(color, norm_y);
                sky = apply_inner_effects(sky, -d_out, uv.x, norm_y, uv, 9.0);
                accum = blend_over(accum, sky);
            }
        }
    } else {
        // Lower shimmering water reflection with horizontal ripple bands.
        let ripple = sin(dy * 0.65 - u.idle_time * 4.2 + uv.x * 18.0) * 0.012;
        let refl_val = max(0.0, get_smooth_val(clamp(uv.x + ripple, 0.0, 1.0)));
        let h_down = refl_val * lower_span;
        let d_out = dy - h_down;
        let band_mask = smoothstep(0.15, 0.55, sin(dy * 0.85 - u.idle_time * 3.0) * 0.5 + 0.5);
        if (d_out <= glow_margin * 0.6) {
            if (d_out > 0.0) {
                let halo = exp(-d_out / (5.0 * u.bloom + 0.1)) * u.bloom * 0.45 * band_mask;
                accum = blend_over(accum, vec4<f32>(color.rgb, color.a * halo));
            } else {
                let norm_y = clamp(dy / max(1.0, h_down), 0.0, 1.0);
                let refl_alpha = (1.0 - norm_y * 0.72) * (0.42 + 0.32 * band_mask) * color.a;
                let refl_rgb = mix(color.rgb, sample_ramp(1.0 - uv.x).rgb, 0.25);
                accum = blend_over(accum, vec4<f32>(refl_rgb, refl_alpha));
            }
        }
    }

    return accum;
}

// -----------------------------------------------------------------------------
// Fragment Entrypoint
// -----------------------------------------------------------------------------

@fragment
fn fs_main(in: VertexOut) -> @location(0) vec4<f32> {
    let pos = vec2<f32>(in.uv.x * u.resolution_x, in.uv.y * u.resolution_y);
    let px = 1.0 / max(1.0, u.scale_factor);

    var out: vec4<f32>;
    switch (u.style_id) {
        case 0u: { out = render_bars(in.uv, pos, px); }
        case 1u: { out = render_segments(pos, px); }
        case 2u: { out = render_dots(pos, px); }
        case 3u, 4u: { out = render_wave_or_line(in.uv, pos, px); }
        case 5u, 6u: { out = render_radial_or_circle(pos, px); }
        case 7u: { out = render_spectrum(in.uv, pos); }
        case 8u: { out = render_aurora(in.uv, pos); }
        case 9u: { out = render_psychedelic(pos); }
        case 10u: { out = render_kaleidoscope(pos); }
        case 11u: { out = render_nebula(in.uv, pos); }
        case 12u: { out = render_lightning(in.uv, pos); }
        case 13u: { out = render_perimeter(in.uv, pos); }
        case 14u: { out = render_monitor(in.uv, pos); }
        case 15u: { out = render_horizon(in.uv, pos); }
        default: { out = render_bars(in.uv, pos, px); }
    }

    if (out.a <= 0.0005) {
        return vec4<f32>(0.0);
    }
    return finalize(out);
}
