// Dusky Waves — Fullscreen-Triangle WGSL Visualizer Shader (19 Styles)
//
// Uniform buffer layout (exact 2,464 bytes, 16-byte aligned throughout):
//   offset    0..16   : u32 style_id, u32 bars, u32 segments_count, u32 packed_modes
//   offset   16..32   : f32 thickness, f32 fade_amount, f32 bloom, f32 inner_glow
//   offset   32..48   : f32 specular_shine, f32 stardust, f32 idle_time, f32 scale_factor
//   offset   48..64   : f32 resolution_x, f32 resolution_y, f32 content_height, f32 beat_energy
//   offset   64..160  : array<vec4<f32>, 6>  ramp    (6 RGBA stops)
//   offset  160..1184 : array<vec4<f32>, 64> data    (256 smoothed spectrum floats)
//   offset 1184..2208 : array<vec4<f32>, 64> peaks   (256 gravity peak-hold floats)
//   offset 2208..2464 : array<vec4<f32>, 16> ripples (16 active water-drop impulses: nx, ny, age, strength)
//
// packed_modes bit layout:
//   bits  0..3  : position_id (0 = top, 1 = center, 2 = bottom)
//   bits  4..7  : fade_dir_id (0 = fade_to_base, 1 = fade_to_tip, 2 = solid)
//   bit   8     : shape_rounded
//   bit   9     : peak_caps
//   bit   10    : premultiply_alpha
//   bit   11    : linearize_srgb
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
    ripples: array<vec4<f32>, 16>,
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
// Unpacking, Hashing, Spline & Math Helpers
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

fn flag_linearize_srgb() -> bool {
    return (u.packed_modes & (1u << 11u)) != 0u;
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
    return style == 5u
        || style == 6u
        || style == 9u
        || style == 10u
        || style == 11u
        || style == 13u
        || style == 18u;
}

fn get_val(i: i32) -> f32 {
    let bars_i = max(1, i32(u.bars));
    if (style_wraps_spectrum(u.style_id)) {
        let wrapped = ((i % bars_i) + bars_i) % bars_i;
        return clamp(read_data(u32(wrapped)), 0.0, 1.0);
    }
    let clamped = clamp(i, 0, bars_i - 1);
    return clamp(read_data(u32(clamped)), 0.0, 1.0);
}

// Fritsch-Carlson / Brodlie harmonic-mean tangent guarantees strict monotonicity
// on uniform grids (no negative undershoot kinks or >1.0 peak overshoot).
fn hermite_tangent(da: f32, db: f32) -> f32 {
    if (da * db <= 0.0) {
        return 0.0;
    }
    return (2.0 * da * db) / (da + db);
}

// Returns vec2(value, dv_dx_norm) using monotone cubic Hermite interpolation.
fn sample_smooth_val_and_deriv(x_norm: f32) -> vec2<f32> {
    let bars_u = max(1u, u.bars);
    if (bars_u <= 1u) {
        return vec2<f32>(get_val(0), 0.0);
    }

    var f_idx: f32;
    var df_dx: f32;
    if (style_wraps_spectrum(u.style_id)) {
        df_dx = f32(bars_u);
        f_idx = fmod_pos(x_norm, 1.0) * df_dx;
    } else {
        df_dx = f32(bars_u - 1u);
        f_idx = clamp(x_norm, 0.0, 1.0) * df_dx;
    }

    let i = i32(floor(f_idx));
    let t = f_idx - f32(i);

    let y0 = get_val(i - 1);
    let y1 = get_val(i);
    let y2 = get_val(i + 1);
    let y3 = get_val(i + 2);

    let d0 = y1 - y0;
    let d1 = y2 - y1;
    let d2 = y3 - y2;

    let m1 = hermite_tangent(d0, d1);
    let m2 = hermite_tangent(d1, d2);

    let t2 = t * t;
    let t3 = t2 * t;

    let h00 = 2.0 * t3 - 3.0 * t2 + 1.0;
    let h10 = t3 - 2.0 * t2 + t;
    let h01 = -2.0 * t3 + 3.0 * t2;
    let h11 = t3 - t2;

    let val = clamp(h00 * y1 + h10 * m1 + h01 * y2 + h11 * m2, 0.0, 1.0);

    let dh00 = 6.0 * t2 - 6.0 * t;
    let dh10 = 3.0 * t2 - 4.0 * t + 1.0;
    let dh01 = -6.0 * t2 + 6.0 * t;
    let dh11 = 3.0 * t2 - 2.0 * t;

    let dv_dt = dh00 * y1 + dh10 * m1 + dh01 * y2 + dh11 * m2;
    return vec2<f32>(val, dv_dt * df_dx);
}

fn get_smooth_val(x_norm: f32) -> f32 {
    return sample_smooth_val_and_deriv(x_norm).x;
}

// Clamped perpendicular distance multipliers prevent vertical streaking on steep transients.
fn perp_factor_edge(slope: f32) -> f32 {
    return inverseSqrt(1.0 + min(slope * slope, 36.0));
}

fn perp_factor_bloom(slope: f32) -> f32 {
    return inverseSqrt(1.0 + min(slope * slope, 6.25));
}

fn sd_rounded_box(p: vec2<f32>, b: vec2<f32>, r: f32) -> f32 {
    let q = abs(p) - b + vec2<f32>(r);
    return min(max(q.x, q.y), 0.0) + length(max(q, vec2<f32>(0.0))) - r;
}

// Crisp 1-physical-pixel signed anti-aliasing (no HiDPI logical blur floor).
fn aa_signed(d: f32, px: f32) -> f32 {
    let half_px = 0.5 * px;
    return 1.0 - smoothstep(-half_px, half_px, d);
}

// Windowed smooth bloom: capped at ~0.42*bloom and reaches exact 0.0 (C1 smooth) at margin.
fn bloom_falloff(dist: f32, margin: f32, decay: f32) -> f32 {
    if (u.bloom <= 0.001 || margin <= 0.001 || dist >= margin) {
        return 0.0;
    }
    let d = max(0.0, dist);
    let w = 1.0 - d / margin;
    return exp(-d / max(0.25, decay)) * (w * w) * u.bloom * 0.42;
}

fn accumulate_bloom(acc: vec4<f32>, src_rgb: vec3<f32>, src_a: f32) -> vec4<f32> {
    let sa = clamp(src_a, 0.0, 1.0);
    if (sa <= 0.0001) {
        return acc;
    }
    let new_a = 1.0 - (1.0 - acc.a) * (1.0 - sa);
    let rgb = (acc.rgb * acc.a + src_rgb * sa) / max(0.0001, acc.a + sa);
    return vec4<f32>(rgb, new_a);
}

// Exact coverage composition of an anti-aliased shape body over its outer bloom halo.
fn compose_body_and_halo(body: vec4<f32>, body_cov: f32, halo: vec4<f32>) -> vec4<f32> {
    let bc = clamp(body_cov, 0.0, 1.0);
    let hc = 1.0 - bc;
    let ba = clamp(body.a, 0.0, 1.0) * bc;
    let ha = clamp(halo.a, 0.0, 1.0) * hc;
    let a = ba + ha;
    if (a <= 0.0001) {
        return vec4<f32>(0.0);
    }
    let rgb = (body.rgb * ba + halo.rgb * ha) / a;
    return vec4<f32>(rgb, a);
}

fn blend_over(dst: vec4<f32>, src: vec4<f32>) -> vec4<f32> {
    let sa = clamp(src.a, 0.0, 1.0);
    let da = clamp(dst.a, 0.0, 1.0);
    let a = sa + da * (1.0 - sa);
    if (a <= 0.0001) {
        return vec4<f32>(0.0);
    }
    let rgb = (src.rgb * sa + dst.rgb * da * (1.0 - sa)) / a;
    return vec4<f32>(rgb, a);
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

// Fast 32-bit integer PCG/Wang hash (zero trigonometric cost, zero long-uptime banding).
fn hash_u32(x_in: u32) -> u32 {
    var x = x_in;
    x = (x ^ (x >> 16u)) * 0x7feb352du;
    x = (x ^ (x >> 15u)) * 0x846ca68bu;
    return x ^ (x >> 16u);
}

fn hash21_i32(p: vec2<i32>) -> f32 {
    let ux = bitcast<u32>(p.x);
    let uy = bitcast<u32>(p.y);
    let h = hash_u32(ux ^ hash_u32(uy * 0x9e3779b1u + 0x85ebca6bu));
    return f32(h >> 8u) * (1.0 / 16777216.0);
}

fn noise2(p: vec2<f32>) -> f32 {
    let i = vec2<i32>(floor(p));
    let f = fract(p);
    let s = f * f * (3.0 - 2.0 * f);
    let a = hash21_i32(i);
    let b = hash21_i32(i + vec2<i32>(1, 0));
    let c = hash21_i32(i + vec2<i32>(0, 1));
    let d = hash21_i32(i + vec2<i32>(1, 1));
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

fn calc_specular(x: f32, norm_y: f32) -> f32 {
    if (u.specular_shine <= 0.001) {
        return 0.0;
    }
    let sweep = max(0.0, sin(x * 6.0 + u.idle_time * 1.8) * 0.5 + 0.5);
    let glint = pow(sweep, 8.0) * u.specular_shine;
    return glint * (1.0 - norm_y * 0.6);
}

// Isotropic logical pixel-space stardust (circular sparkles on any strip aspect ratio).
fn calc_stardust(pos: vec2<f32>) -> f32 {
    if (u.stardust <= 0.001) {
        return 0.0;
    }
    let cell_px = 28.0;
    let drift_y = u.idle_time * 22.0;
    let st = vec2<f32>(pos.x / cell_px, (pos.y - drift_y) / cell_px);
    let ipos = vec2<i32>(floor(st));
    let fpos = fract(st);
    let rnd = hash21_i32(ipos);
    let jx = 0.25 + 0.5 * hash21_i32(ipos + vec2<i32>(37, 17));
    let jy = 0.25 + 0.5 * hash21_i32(ipos + vec2<i32>(73, 53));
    let dist = length(fpos - vec2<f32>(jx, jy));
    let twinkle = 0.65 + 0.35 * sin(u.idle_time * 3.5 + rnd * TAU);
    return (1.0 - smoothstep(0.0, 0.14, dist)) * step(0.89, rnd) * twinkle * u.stardust;
}

fn apply_inner_effects(
    col_in: vec4<f32>,
    edge_dist: f32,
    spec_x: f32,
    norm_y: f32,
    pos: vec2<f32>,
    rim_scale: f32,
) -> vec4<f32> {
    var col = col_in;
    if (u.inner_glow > 0.001) {
        let rim = exp(-max(0.0, edge_dist) / (rim_scale * u.inner_glow + 0.25)) * u.inner_glow;
        let bright = min(vec3<f32>(1.0), col.rgb * 1.65 + vec3<f32>(0.25));
        col = vec4<f32>(mix(col.rgb, bright, rim * 0.85), col.a);
    }
    if (u.specular_shine > 0.001) {
        let glint = calc_specular(spec_x, norm_y);
        col = vec4<f32>(col.rgb + vec3<f32>(0.95, 0.98, 1.0) * glint, col.a);
    }
    if (u.stardust > 0.001) {
        let spark = calc_stardust(pos);
        col = vec4<f32>(col.rgb + vec3<f32>(0.9, 0.96, 1.0) * spark, col.a);
    }
    return col;
}

fn srgb_to_linear_ch(c: f32) -> f32 {
    if (c <= 0.04045) {
        return c / 12.92;
    }
    return pow((c + 0.055) / 1.055, 2.4);
}

fn srgb_to_linear(rgb: vec3<f32>) -> vec3<f32> {
    return vec3<f32>(
        srgb_to_linear_ch(rgb.r),
        srgb_to_linear_ch(rgb.g),
        srgb_to_linear_ch(rgb.b),
    );
}

// Hue-preserving highlight shoulder strictly bounding straight RGB to [0, 1] before premultiply.
fn tonemap_straight_rgb(rgb_in: vec3<f32>) -> vec3<f32> {
    let rgb = max(rgb_in, vec3<f32>(0.0));
    let peak = max(rgb.r, max(rgb.g, rgb.b));
    if (peak <= 1.0) {
        return rgb;
    }
    let norm = rgb / peak;
    let white_lift = clamp((peak - 1.0) * 0.32, 0.0, 0.6);
    return clamp(mix(norm, vec3<f32>(1.0), white_lift), vec3<f32>(0.0), vec3<f32>(1.0));
}

fn finalize(c_in: vec4<f32>) -> vec4<f32> {
    let a = clamp(c_in.a, 0.0, 1.0);
    if (a <= 0.0005) {
        return vec4<f32>(0.0);
    }
    var rgb = tonemap_straight_rgb(c_in.rgb);
    if (flag_linearize_srgb()) {
        rgb = srgb_to_linear(rgb);
    }
    if (flag_premultiply()) {
        return vec4<f32>(rgb * a, a);
    }
    return vec4<f32>(rgb, a);
}

// -----------------------------------------------------------------------------
// Style 0: Bars (rounded caps, neighbor-cell smooth bloom, optional peak caps)
// -----------------------------------------------------------------------------

fn bar_sdf_and_norm_y(
    dx: f32,
    pos_y: f32,
    bar_w: f32,
    h_val: f32,
    pos_mode: u32,
) -> vec2<f32> {
    var norm_y: f32;
    var sd: f32;
    if (pos_mode == 0u) {
        norm_y = clamp(pos_y / max(1.0, h_val), 0.0, 1.0);
        if (flag_shape_rounded()) {
            let r = min(bar_w * 0.5, h_val * 0.5);
            let ext_h = h_val + r;
            let p_box = vec2<f32>(dx, pos_y - (h_val - ext_h * 0.5));
            sd = max(sd_rounded_box(p_box, vec2<f32>(bar_w * 0.5, ext_h * 0.5), r), -pos_y);
        } else {
            let p_box = vec2<f32>(dx, pos_y - h_val * 0.5);
            sd = sd_rounded_box(p_box, vec2<f32>(bar_w * 0.5, h_val * 0.5), 0.0);
        }
    } else if (pos_mode == 2u) {
        norm_y = clamp((u.resolution_y - pos_y) / max(1.0, h_val), 0.0, 1.0);
        let y_top = u.resolution_y - h_val;
        if (flag_shape_rounded()) {
            let r = min(bar_w * 0.5, h_val * 0.5);
            let ext_h = h_val + r;
            let p_box = vec2<f32>(dx, pos_y - (y_top + ext_h * 0.5));
            sd = max(
                sd_rounded_box(p_box, vec2<f32>(bar_w * 0.5, ext_h * 0.5), r),
                pos_y - u.resolution_y,
            );
        } else {
            let p_box = vec2<f32>(dx, pos_y - (u.resolution_y - h_val * 0.5));
            sd = sd_rounded_box(p_box, vec2<f32>(bar_w * 0.5, h_val * 0.5), 0.0);
        }
    } else {
        let half_h = h_val * 0.5;
        norm_y = clamp(abs(pos_y - u.resolution_y * 0.5) / max(1.0, half_h), 0.0, 1.0);
        let r = select(0.0, min(bar_w * 0.5, half_h), flag_shape_rounded());
        let p_box = vec2<f32>(dx, pos_y - u.resolution_y * 0.5);
        sd = sd_rounded_box(p_box, vec2<f32>(bar_w * 0.5, half_h), r);
    }
    return vec2<f32>(sd, norm_y);
}

fn bar_cap_sdf(dx: f32, pos_y: f32, bar_w: f32, cap_h: f32, cap_r: f32, p_h: f32, pos_mode: u32) -> f32 {
    if (pos_mode == 0u) {
        return sd_rounded_box(
            vec2<f32>(dx, pos_y - p_h),
            vec2<f32>(bar_w * 0.5, cap_h * 0.5),
            cap_r,
        );
    } else if (pos_mode == 2u) {
        return sd_rounded_box(
            vec2<f32>(dx, pos_y - (u.resolution_y - p_h)),
            vec2<f32>(bar_w * 0.5, cap_h * 0.5),
            cap_r,
        );
    }
    let dy = abs(pos_y - u.resolution_y * 0.5) - p_h * 0.5;
    return sd_rounded_box(
        vec2<f32>(dx, dy),
        vec2<f32>(bar_w * 0.5, cap_h * 0.5),
        cap_r,
    );
}

fn render_bars(uv: vec2<f32>, pos: vec2<f32>, px: f32) -> vec4<f32> {
    let bars_i = max(1, i32(u.bars));
    let bars_f = f32(bars_i);
    let bar_full_w = u.resolution_x / bars_f;
    let bar_idx_i = i32(floor(pos.x / bar_full_w));
    if (bar_idx_i < 0 || bar_idx_i >= bars_i) {
        return vec4<f32>(0.0);
    }

    let gap = bar_full_w * (1.0 - u.thickness);
    let bar_w = max(0.5, bar_full_w - gap);
    let pos_mode = position_id();
    let glow_margin = 22.0 * u.bloom;
    let cap_h = clamp(u.thickness * 3.5 + 1.5, 2.0, 5.0);
    let cap_r = select(0.0, min(bar_w * 0.5, cap_h * 0.5), flag_shape_rounded());
    let cap_glow_margin = 10.0 * u.bloom;
    let reach = select(0, min(6, i32(ceil(glow_margin / max(1.0, bar_full_w)))), u.bloom > 0.001);

    var halo_acc = vec4<f32>(0.0);
    var own_body = vec4<f32>(0.0);
    var own_body_cov = 0.0;
    var cap_body = vec4<f32>(0.0);
    var cap_cov = 0.0;

    let j_lo = max(0, bar_idx_i - reach);
    let j_hi = min(bars_i - 1, bar_idx_i + reach);
    for (var j = j_lo; j <= j_hi; j = j + 1) {
        let j_u = u32(j);
        let val = max(0.0, read_data(j_u));
        let peak = max(0.0, read_peak(j_u));
        if (val <= 0.001 && (!flag_peak_caps() || peak <= 0.001)) {
            continue;
        }

        let center_x = (f32(j) + 0.5) * bar_full_w;
        let dx = pos.x - center_x;
        let base_color = sample_ramp(f32(j) / max(1.0, bars_f - 1.0));
        let h_val = val * u.content_height;

        if (val > 0.001 && h_val > 0.25) {
            let res = bar_sdf_and_norm_y(dx, pos.y, bar_w, h_val, pos_mode);
            let sd = res.x;
            let norm_y = res.y;

            if (u.bloom > 0.001 && sd < glow_margin) {
                let amp_fade = smoothstep(0.002, 0.025, val);
                let edge_alpha = apply_grad(base_color, norm_y).a;
                let ha = bloom_falloff(sd, glow_margin, 5.5 * u.bloom + 0.25) * edge_alpha * amp_fade;
                let hrgb = base_color.rgb * (1.0 + 0.35 * u.bloom);
                halo_acc = accumulate_bloom(halo_acc, hrgb, ha);
            }

            if (j == bar_idx_i && sd <= 0.5 * px) {
                var body = apply_grad(base_color, norm_y);
                body = apply_inner_effects(body, -sd, uv.x, norm_y, pos, 8.0);
                own_body = body;
                own_body_cov = aa_signed(sd, px);
            }
        }

        if (flag_peak_caps() && peak > 0.001) {
            let p_h = peak * u.content_height;
            let cap_sd = bar_cap_sdf(dx, pos.y, bar_w, cap_h, cap_r, p_h, pos_mode);
            let cap_rgb = mix(base_color.rgb, vec3<f32>(1.0), 0.55);

            if (u.bloom > 0.001 && cap_sd < cap_glow_margin) {
                let ha = bloom_falloff(cap_sd, cap_glow_margin, 3.5 * u.bloom + 0.25) * base_color.a * 0.75;
                halo_acc = accumulate_bloom(halo_acc, cap_rgb, ha);
            }
            if (j == bar_idx_i && cap_sd <= 0.5 * px) {
                cap_body = vec4<f32>(cap_rgb, base_color.a);
                cap_cov = aa_signed(cap_sd, px);
            }
        }
    }

    var out_col = compose_body_and_halo(own_body, own_body_cov, halo_acc);
    if (cap_cov > 0.0001) {
        out_col = blend_over(out_col, vec4<f32>(cap_body.rgb, cap_body.a * cap_cov));
    }
    return out_col;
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

    let center = vec2<f32>(gap * 0.5 + bar_w * 0.5, seg_gap * 0.5 + cell_h * 0.5);
    let box_half = vec2<f32>(max(0.25, bar_w * 0.5), max(0.5, cell_h * 0.5));
    let radius = select(0.0, min(min(cell_h, bar_w) * 0.35, min(box_half.x, box_half.y)), flag_shape_rounded());
    let d = sd_rounded_box(vec2<f32>(local_x, local_y) - center, box_half, radius);

    let cell_glow_margin = min(min(gap, seg_gap) * 0.5, 4.0 * u.bloom);
    if (d > max(0.5 * px, cell_glow_margin)) {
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
        color = vec4<f32>(grad.rgb * (1.0 + 0.2 * u.bloom), grad.a * intensity);
    }

    let body_cov = aa_signed(d, px);
    let ha = bloom_falloff(d, cell_glow_margin, 2.0 * u.bloom + 0.25) * color.a * 0.7;
    return compose_body_and_halo(color, body_cov, vec4<f32>(color.rgb, ha));
}

// -----------------------------------------------------------------------------
// Style 2: Dots (floating glowing orbs with neighbor-cell bloom)
// -----------------------------------------------------------------------------

fn render_dots(pos: vec2<f32>, px: f32) -> vec4<f32> {
    let bars_i = max(1, i32(u.bars));
    let bars_f = f32(bars_i);
    let bar_full_w = u.resolution_x / bars_f;
    let bar_idx_i = i32(floor(pos.x / bar_full_w));
    if (bar_idx_i < 0 || bar_idx_i >= bars_i) {
        return vec4<f32>(0.0);
    }

    let gap = bar_full_w * (1.0 - u.thickness);
    let bar_w = max(1.0, bar_full_w - gap);
    let radius = max(1.0, bar_w * 0.5);
    let glow_margin = 14.0 * u.bloom;
    let pos_mode = position_id();
    let reach = select(0, min(6, i32(ceil((radius + glow_margin) / max(1.0, bar_full_w)))), u.bloom > 0.001);

    var halo_acc = vec4<f32>(0.0);
    var body_col = vec4<f32>(0.0);
    var body_cov = 0.0;

    let j_lo = max(0, bar_idx_i - reach);
    let j_hi = min(bars_i - 1, bar_idx_i + reach);
    for (var j = j_lo; j <= j_hi; j = j + 1) {
        let val = max(0.0, read_data(u32(j)));
        if (val <= 0.001) {
            continue;
        }
        let center_x = (f32(j) + 0.5) * bar_full_w;
        var center_y: f32;
        if (pos_mode == 0u) {
            center_y = val * u.content_height;
        } else if (pos_mode == 2u) {
            center_y = u.resolution_y - val * u.content_height;
        } else {
            center_y = u.resolution_y * 0.5 - val * u.content_height * 0.5;
        }

        let d = length(pos - vec2<f32>(center_x, center_y)) - radius;
        if (d > max(0.5 * px, glow_margin)) {
            continue;
        }

        let base_color = sample_ramp(f32(j) / max(1.0, bars_f - 1.0));
        if (u.bloom > 0.001 && d < glow_margin) {
            let amp_fade = smoothstep(0.002, 0.025, val);
            let ha = bloom_falloff(d, glow_margin, 4.5 * u.bloom + 0.25) * base_color.a * amp_fade;
            halo_acc = accumulate_bloom(halo_acc, base_color.rgb * (1.0 + 0.35 * u.bloom), ha);
        }

        if (d <= 0.5 * px) {
            let cov = aa_signed(d, px);
            if (cov > body_cov) {
                body_cov = cov;
                body_col = base_color;
            }
        }
    }

    return compose_body_and_halo(body_col, body_cov, halo_acc);
}

// -----------------------------------------------------------------------------
// Styles 3 & 4: Wave (monotone Hermite filled) & Line (smooth glowing trace)
// -----------------------------------------------------------------------------

fn render_wave_or_line(uv: vec2<f32>, pos: vec2<f32>, px: f32) -> vec4<f32> {
    let sampled = sample_smooth_val_and_deriv(uv.x);
    let val = sampled.x;
    let dv_dx_norm = sampled.y;
    let color = sample_ramp(uv.x);
    let pos_mode = position_id();

    var curve_y: f32;
    var norm_y: f32;
    var slope_scale: f32;
    if (pos_mode == 0u) {
        curve_y = val * u.content_height;
        norm_y = clamp(pos.y / max(1.0, curve_y), 0.0, 1.0);
        slope_scale = u.content_height;
    } else if (pos_mode == 2u) {
        curve_y = u.resolution_y - val * u.content_height;
        norm_y = clamp((u.resolution_y - pos.y) / max(1.0, val * u.content_height), 0.0, 1.0);
        slope_scale = u.content_height;
    } else {
        let half_h = val * u.content_height * 0.5;
        curve_y = u.resolution_y * 0.5 - half_h;
        norm_y = clamp(abs(pos.y - u.resolution_y * 0.5) / max(1.0, half_h), 0.0, 1.0);
        slope_scale = u.content_height * 0.5;
    }

    let slope = dv_dx_norm * (slope_scale / max(1.0, u.resolution_x));
    let pf_edge = perp_factor_edge(slope);
    let pf_bloom = perp_factor_bloom(slope);

    // Style 3: Filled Wave
    if (u.style_id == 3u) {
        let amp_mask = smoothstep(0.0005, 0.005, val);
        if (amp_mask <= 0.0001) {
            return vec4<f32>(0.0);
        }

        var d_outside: f32;
        if (pos_mode == 0u) {
            d_outside = pos.y - curve_y;
        } else if (pos_mode == 2u) {
            d_outside = curve_y - pos.y;
        } else {
            d_outside = abs(pos.y - u.resolution_y * 0.5) - val * u.content_height * 0.5;
        }

        let d_edge = d_outside * pf_edge;
        let d_bloom = d_outside * pf_bloom;
        let glow_margin = 28.0 * u.bloom;

        if (d_bloom > glow_margin && d_edge > 0.5 * px) {
            return vec4<f32>(0.0);
        }

        let body_cov = aa_signed(d_edge, px) * amp_mask;
        var body = vec4<f32>(0.0);
        if (body_cov > 0.0001) {
            body = apply_grad(color, norm_y);
            body = apply_inner_effects(body, max(0.0, -d_edge), uv.x, norm_y, pos, 10.0);
        }

        var halo = vec4<f32>(0.0);
        if (u.bloom > 0.001 && d_bloom < glow_margin) {
            let edge_alpha = apply_grad(color, 1.0).a;
            let amp_bloom = smoothstep(0.002, 0.03, val);
            let ha = bloom_falloff(d_bloom, glow_margin, 7.0 * u.bloom + 0.25) * edge_alpha * amp_bloom;
            halo = vec4<f32>(color.rgb * (1.0 + 0.35 * u.bloom), ha);
        }

        return compose_body_and_halo(body, body_cov, halo);
    }

    // Style 4: Smooth Glowing Line
    let lw = u.thickness * 5.0 + 1.0;
    let d = abs(pos.y - curve_y);
    let d_edge = d * pf_edge - lw;
    let d_bloom = d * pf_bloom - lw;
    let glow_margin = 16.0 * u.bloom;

    if (d_bloom > glow_margin && d_edge > 0.5 * px) {
        return vec4<f32>(0.0);
    }

    let body_cov = aa_signed(d_edge, px);
    var halo = vec4<f32>(0.0);
    if (u.bloom > 0.001 && d_bloom < glow_margin) {
        let ha = bloom_falloff(d_bloom, glow_margin, 5.0 * u.bloom + 0.25) * color.a;
        halo = vec4<f32>(color.rgb * (1.0 + 0.35 * u.bloom), ha);
    }
    return compose_body_and_halo(color, body_cov, halo);
}

// -----------------------------------------------------------------------------
// Styles 5 & 6: Radial (pulsing ring + neighbor bloom + peak caps) & Circle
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
    let bars_i = max(1, i32(u.bars));
    let bars_f = f32(bars_i);
    let bar_idx_i = min(i32(floor(norm_idx * bars_f)), bars_i - 1);

    if (u.style_id == 5u) {
        ring_r = ring_r * (1.0 + 0.25 * u.beat_energy);

        let arc_full_w = (TAU * ring_r) / bars_f;
        let gap = arc_full_w * (1.0 - u.thickness);
        let bar_w = max(1.0, arc_full_w - gap);
        let glow_margin = 14.0 * u.bloom;
        let reach = select(0, min(6, i32(ceil(glow_margin / max(1.0, arc_full_w)))), u.bloom > 0.001);

        let ring_d = abs(dist - ring_r);
        let ring_aa = aa_signed(ring_d - 1.0, px);
        var ring_col = vec4<f32>(0.0);
        if (ring_aa > 0.001) {
            ring_col = vec4<f32>(u.ramp[0].rgb, u.ramp[0].a * ring_aa * 0.6);
        }

        var halo_acc = vec4<f32>(0.0);
        var body_col = vec4<f32>(0.0);
        var body_cov = 0.0;
        var cap_col = vec4<f32>(0.0);
        var cap_cov = 0.0;

        for (var offset = -reach; offset <= reach; offset = offset + 1) {
            let j_i = ((bar_idx_i + offset) % bars_i + bars_i) % bars_i;
            let j_u = u32(j_i);
            let val = max(0.0, read_data(j_u));
            let peak = max(0.0, read_peak(j_u));
            let base_color = sample_ramp(f32(j_i) / max(1.0, bars_f - 1.0));
            let bar_h = max(2.0, max_len * val);

            let ang_center = ((f32(j_i) + 0.5) / bars_f) * TAU + PI * 0.5;
            let dir = vec2<f32>(cos(ang_center), sin(ang_center));
            let radial_y = dot(d_vec, dir) - ring_r;
            let tangent_x = dot(d_vec, vec2<f32>(-dir.y, dir.x));

            let r_cap = select(0.0, min(bar_w * 0.5, bar_h * 0.5), flag_shape_rounded());
            let bar_sd = sd_rounded_box(
                vec2<f32>(tangent_x, radial_y - bar_h * 0.5),
                vec2<f32>(bar_w * 0.5, bar_h * 0.5),
                r_cap,
            );
            let norm_y = clamp(radial_y / max(1.0, bar_h), 0.0, 1.0);

            if (u.bloom > 0.001 && bar_sd < glow_margin) {
                let amp_fade = smoothstep(0.002, 0.025, val);
                let edge_alpha = apply_grad(base_color, norm_y).a;
                let ha = bloom_falloff(bar_sd, glow_margin, 4.5 * u.bloom + 0.25) * edge_alpha * amp_fade;
                halo_acc = accumulate_bloom(halo_acc, base_color.rgb * (1.0 + 0.35 * u.bloom), ha);
            }

            if (bar_sd <= 0.5 * px) {
                let cov = aa_signed(bar_sd, px);
                if (cov > body_cov) {
                    var bcol = apply_grad(base_color, norm_y);
                    if (ring_aa > 0.001) {
                        bcol = vec4<f32>(mix(bcol.rgb, u.ramp[0].rgb, ring_aa * 0.5), bcol.a);
                    }
                    body_col = bcol;
                    body_cov = cov;
                }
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
                    let ccov = aa_signed(cap_sd, px);
                    if (ccov > cap_cov) {
                        let cap_rgb = mix(base_color.rgb, vec3<f32>(1.0), 0.55);
                        cap_col = vec4<f32>(cap_rgb, base_color.a);
                        cap_cov = ccov;
                    }
                }
            }
        }

        let bar_and_halo = compose_body_and_halo(body_col, body_cov, halo_acc);
        var out_col = blend_over(ring_col, bar_and_halo);
        if (cap_cov > 0.0001) {
            out_col = blend_over(out_col, vec4<f32>(cap_col.rgb, cap_col.a * cap_cov));
        }
        return out_col;
    }

    // Style 6: Smooth Liquid Circle
    let sampled = sample_smooth_val_and_deriv(norm_idx);
    let target_r = ring_r + max_len * sampled.x;
    let dr_ds = (max_len * sampled.y / TAU) / max(1.0, dist);
    let d_out = dist - target_r;
    let d_edge = d_out * perp_factor_edge(dr_ds);
    let d_bloom = d_out * perp_factor_bloom(dr_ds);
    let glow_margin = 20.0 * u.bloom;

    if (d_bloom > glow_margin && d_edge > 0.5 * px) {
        return vec4<f32>(0.0);
    }

    let span = ring_r + max_len;
    let smooth_color = sample_ramp(clamp((pos.x - (center.x - span)) / max(1.0, 2.0 * span), 0.0, 1.0));
    let body_cov = aa_signed(d_edge, px);

    var body = vec4<f32>(0.0);
    if (body_cov > 0.0001) {
        let norm_y = clamp((dist - ring_r) / max(1.0, target_r - ring_r), 0.0, 1.0);
        body = apply_grad(smooth_color, norm_y);
        let rim = (1.0 - smoothstep(0.0, 3.0, max(0.0, -d_edge))) * (0.25 + 0.65 * u.bloom);
        let rim_rgb = min(vec3<f32>(1.0), smooth_color.rgb * (1.0 + 0.4 * u.bloom) + vec3<f32>(0.15));
        body = vec4<f32>(mix(body.rgb, rim_rgb, rim), body.a);
    }

    var halo = vec4<f32>(0.0);
    if (u.bloom > 0.001 && d_bloom < glow_margin) {
        let edge_alpha = apply_grad(smooth_color, 1.0).a;
        let ha = bloom_falloff(d_bloom, glow_margin, 6.0 * u.bloom + 0.25) * edge_alpha;
        halo = vec4<f32>(smooth_color.rgb * (1.0 + 0.35 * u.bloom), ha);
    }

    return compose_body_and_halo(body, body_cov, halo);
}

// -----------------------------------------------------------------------------
// Style 7: Spectrum Oscilloscope Dual-Beam Interference
// -----------------------------------------------------------------------------

fn render_spectrum(uv: vec2<f32>, pos: vec2<f32>) -> vec4<f32> {
    let s1 = sample_smooth_val_and_deriv(uv.x);
    let s2 = sample_smooth_val_and_deriv(clamp(uv.x + 0.04 * sin(u.idle_time * 2.0), 0.0, 1.0));
    let color = sample_ramp(uv.x);
    let pos_mode = position_id();

    var curve_y1: f32;
    var curve_y2: f32;
    var scale1: f32;
    var scale2: f32;
    if (pos_mode == 0u) {
        curve_y1 = s1.x * u.content_height;
        curve_y2 = s2.x * u.content_height * 0.85;
        scale1 = u.content_height;
        scale2 = u.content_height * 0.85;
    } else if (pos_mode == 2u) {
        curve_y1 = u.resolution_y - s1.x * u.content_height;
        curve_y2 = u.resolution_y - s2.x * u.content_height * 0.85;
        scale1 = u.content_height;
        scale2 = u.content_height * 0.85;
    } else {
        curve_y1 = u.resolution_y * 0.5 - s1.x * u.content_height * 0.5;
        curve_y2 = u.resolution_y * 0.5 + s2.x * u.content_height * 0.5;
        scale1 = u.content_height * 0.5;
        scale2 = u.content_height * 0.5;
    }

    let inv_w = 1.0 / max(1.0, u.resolution_x);
    let d1 = abs(pos.y - curve_y1) * perp_factor_edge(s1.y * scale1 * inv_w);
    let d2 = abs(pos.y - curve_y2) * perp_factor_edge(s2.y * scale2 * inv_w);

    let beam_w = 3.0 + u.thickness * 2.5;
    let max_d = beam_w * 5.0;
    let w1 = max(0.0, 1.0 - d1 / max_d);
    let w2 = max(0.0, 1.0 - d2 / max_d);
    let beam1 = exp(-d1 / beam_w) * (w1 * w1);
    let beam2 = exp(-d2 / beam_w) * (w2 * w2);
    let interference = beam1 * beam2 * 2.2;

    let alpha = clamp(beam1 + beam2 + interference, 0.0, 1.0) * color.a;
    if (alpha <= 0.0005) {
        return vec4<f32>(0.0);
    }
    let rgb = color.rgb * (beam1 + beam2) + vec3<f32>(0.3, 0.8, 1.0) * interference;
    return vec4<f32>(rgb / max(0.25, beam1 + beam2 + interference), alpha);
}

// -----------------------------------------------------------------------------
// Style 8: Aurora Plasma Ribbon
// -----------------------------------------------------------------------------

fn render_aurora(uv: vec2<f32>, pos: vec2<f32>) -> vec4<f32> {
    let sampled = sample_smooth_val_and_deriv(uv.x);
    let val = sampled.x;
    let dv_dx = sampled.y;
    let color = sample_ramp(uv.x);
    let pos_mode = position_id();

    let s1 = sin(uv.x * 12.0 + u.idle_time * 2.5);
    let c1 = cos(uv.x * 12.0 + u.idle_time * 2.5);
    let c2 = cos(uv.x * 20.0 - u.idle_time * 1.8);
    let s2 = sin(uv.x * 20.0 - u.idle_time * 1.8);

    let wave1 = s1 * 15.0 * val;
    let wave2 = c2 * 10.0 * val;
    let dwave1_du = 15.0 * (dv_dx * s1 + val * 12.0 * c1);
    let dwave2_du = 10.0 * (dv_dx * c2 - val * 20.0 * s2);

    var target_y: f32;
    var dy_du: f32;
    if (pos_mode == 0u) {
        target_y = val * u.content_height + wave1;
        dy_du = dv_dx * u.content_height + dwave1_du;
    } else if (pos_mode == 2u) {
        target_y = u.resolution_y - val * u.content_height - wave1;
        dy_du = -(dv_dx * u.content_height + dwave1_du);
    } else {
        target_y = u.resolution_y * 0.5 + wave1 + wave2;
        dy_du = dwave1_du + dwave2_du;
    }

    let slope = dy_du / max(1.0, u.resolution_x);
    let dist = abs(pos.y - target_y) * perp_factor_bloom(slope);
    let ribbon_width = 18.0 * (1.0 + val);
    let max_dist = ribbon_width * 2.2;
    if (dist >= max_dist) {
        return vec4<f32>(0.0);
    }

    let win = 1.0 - dist / max_dist;
    let plasma = exp(-dist / (ribbon_width * 0.5))
        * (win * win)
        * (0.8 + 0.35 * sin(uv.x * 30.0 + u.idle_time * 4.0));
    let aurora_rgb = mix(color.rgb, vec3<f32>(0.3, 1.0, 0.8), sin(uv.x * 6.0 + u.idle_time) * 0.5 + 0.5);
    return vec4<f32>(aurora_rgb * (0.95 + 0.55 * plasma), color.a * clamp(plasma, 0.0, 1.0));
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
    if (dist >= max_radius || dist < 0.001) {
        return vec4<f32>(0.0);
    }

    let angle = atan2(d.y, d.x);
    let norm_d = dist / max(0.001, max_radius);
    let z = 0.3 / (norm_d + 0.04) + u.idle_time * 1.5;

    let norm_angle = fmod_pos((angle + PI) / TAU, 1.0);
    let val = get_smooth_val(norm_angle);

    let twist = angle + sin(z * 2.0 + val * 4.0) * 0.5;
    let pattern = sin(twist * 8.0) * sin(z * 10.0 - val * 8.0);
    let rings = sin(z * 18.0);
    let trip = clamp((pattern + rings) * 0.5 + val * 0.7, 0.0, 1.0);

    let col1 = 0.5 + 0.5 * cos(vec3<f32>(z * 0.8) + vec3<f32>(0.0, 2.0, 4.0));
    let col2 = 0.5 + 0.5 * sin(vec3<f32>(angle * 3.0 + u.idle_time * 2.0) + vec3<f32>(4.0, 2.0, 0.0));
    let trippy_rgb = mix(col1, col2, 0.5) * (0.95 + trip * 0.65);
    let center_fade = smoothstep(0.001, 0.03, norm_d);
    let alpha = smoothstep(0.1, 0.4, trip)
        * (1.0 - smoothstep(0.72, 1.0, norm_d))
        * center_fade
        * sample_ramp(norm_angle).a;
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
    if (dist >= max_radius || dist < 0.001) {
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
    let val = get_smooth_val(norm_idx);

    let spoke = sin(k_angle * 10.0 + u.idle_time * 0.8);
    let ring = sin(norm_d * 18.0 - u.idle_time * 1.2 - val * 6.0 + spoke * 0.5);
    let mandala = clamp(ring * 0.5 + 0.5 + val * 0.5, 0.0, 1.0);

    let base_color = sample_ramp(norm_idx);
    let final_rgb = mix(base_color.rgb, vec3<f32>(1.0, 0.95, 0.8), mandala * 0.38) * (0.85 + mandala * 0.35);
    let alpha = smoothstep(0.15, 0.42, mandala) * (1.0 - smoothstep(0.78, 1.0, norm_d)) * base_color.a;
    return vec4<f32>(final_rgb, alpha);
}

// -----------------------------------------------------------------------------
// Style 11: Nebula — Audio-Reactive Domain-Warped Plasma Cloud (Fullscreen)
// -----------------------------------------------------------------------------

fn render_nebula(pos: vec2<f32>) -> vec4<f32> {
    let c = vec2<f32>(u.resolution_x * 0.5, u.resolution_y * 0.5);
    let min_dim = max(1.0, min(u.resolution_x, u.resolution_y));
    let d = (pos - c) / min_dim;
    let dist = length(d);
    let max_radius = (u.content_height / max(1.0, u.resolution_y)) * 0.65;
    if (dist >= max_radius) {
        return vec4<f32>(0.0);
    }

    let norm_d = dist / max(0.001, max_radius);
    let angle = atan2(d.y, d.x);
    let norm_ang = fmod_pos((angle + PI) / TAU, 1.0);
    let spec = get_smooth_val(norm_ang);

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
    var rgb = mix(col_a.rgb, col_b.rgb, 0.55) * (0.85 + filament * (0.65 + u.bloom * 0.45));
    rgb = rgb + vec3<f32>(0.9, 0.95, 1.0) * calc_stardust(pos) * (1.0 - norm_d * 0.6);

    let radial_mask = 1.0 - smoothstep(0.45, 1.0, norm_d);
    let energy = clamp(0.35 + spec * 0.7 + u.beat_energy * 0.45, 0.0, 1.0);
    let alpha = smoothstep(0.18, 0.75, filament) * radial_mask * energy * col_a.a;
    return vec4<f32>(rgb, alpha);
}

// -----------------------------------------------------------------------------
// Style 12: Electric Lightning & Thunder Arcs (integer-hashed connected bolts)
// -----------------------------------------------------------------------------

fn bolt_segment_noise(x_px: f32, bucket_px: f32, tick: i32, salt: i32) -> vec2<f32> {
    let bx = x_px / bucket_px;
    let bi = i32(floor(bx));
    let bf = fract(bx);
    let v0 = hash21_i32(vec2<i32>(bi, tick * 131 + salt)) - 0.5;
    let v1 = hash21_i32(vec2<i32>(bi + 1, tick * 131 + salt)) - 0.5;
    return vec2<f32>(mix(v0, v1, bf), (v1 - v0) / bucket_px);
}

fn render_lightning(uv: vec2<f32>, pos: vec2<f32>) -> vec4<f32> {
    let sampled = sample_smooth_val_and_deriv(uv.x);
    let val = sampled.x;
    let dv_dx = sampled.y;
    let color = sample_ramp(uv.x);
    let pos_mode = position_id();

    let tick1 = i32(floor(u.idle_time * 24.0));
    let tick2 = i32(floor(u.idle_time * 18.0));
    let seg1 = bolt_segment_noise(pos.x, 18.0, tick1, 17);
    let jitter_scale = 0.2 + 0.8 * val;
    let wave_hf = sin(uv.x * 80.0 + u.idle_time * 35.0);
    let jagged = (seg1.x * 32.0 + wave_hf * 10.0) * jitter_scale;
    let djagged_dx = (seg1.y * 32.0 + cos(uv.x * 80.0 + u.idle_time * 35.0) * (800.0 / max(1.0, u.resolution_x))) * jitter_scale;

    let inv_w = 1.0 / max(1.0, u.resolution_x);
    var curve_y: f32;
    var slope: f32;
    if (pos_mode == 0u) {
        curve_y = val * u.content_height + jagged;
        slope = dv_dx * u.content_height * inv_w + djagged_dx;
    } else if (pos_mode == 2u) {
        curve_y = u.resolution_y - val * u.content_height - jagged;
        slope = -(dv_dx * u.content_height * inv_w + djagged_dx);
    } else {
        curve_y = u.resolution_y * 0.5 + jagged;
        slope = djagged_dx;
    }

    let raw_dist = abs(pos.y - curve_y);
    let dist_core = raw_dist * perp_factor_edge(slope);
    let dist_aura = raw_dist * perp_factor_bloom(slope);

    let lw = u.thickness * 3.0 + 1.0;
    let core_max = lw * 5.0;
    let cw = max(0.0, 1.0 - dist_core / core_max);
    let core = exp(-dist_core / lw) * (cw * cw);

    let aura_decay = 14.0 + 18.0 * val;
    let aura_max = aura_decay * 3.2;
    let aw = max(0.0, 1.0 - dist_aura / aura_max);
    let aura = exp(-dist_aura / aura_decay)
        * (aw * aw)
        * (0.55 + 0.35 * sin(u.idle_time * 25.0 + uv.x * 10.0))
        * (0.25 + 0.75 * u.bloom);

    let seg_br = bolt_segment_noise(pos.x, 26.0, tick2, 97);
    let branch_dist = abs(pos.y - (curve_y + seg_br.x * 58.0 * val));
    let bw = max(0.0, 1.0 - branch_dist / 14.0);
    let branch = exp(-branch_dist / 2.5) * (bw * bw) * smoothstep(0.35, 0.55, val) * 0.6;

    let total_energy = clamp(core * 1.15 + aura * 0.55 + branch, 0.0, 1.0);
    if (total_energy <= 0.0005) {
        return vec4<f32>(0.0);
    }

    var electric_rgb = mix(color.rgb, vec3<f32>(0.4, 0.8, 1.0), 0.58);
    electric_rgb = mix(electric_rgb, vec3<f32>(1.0), clamp(core, 0.0, 1.0) * 0.85);
    return vec4<f32>(electric_rgb, total_energy * color.a);
}

// -----------------------------------------------------------------------------
// Style 13: 4-Side Screen Perimeter Frame (Fullscreen, Seamless Stadium + Rounded Cutout SDF)
// -----------------------------------------------------------------------------

fn perimeter_stadium_coord(pos: vec2<f32>) -> vec2<f32> {
    let w = max(1.0, u.resolution_x);
    let h = max(1.0, u.resolution_y);
    let hx = w * 0.5;
    let hy = h * 0.5;
    let p = pos - vec2<f32>(hx, hy);

    if (hx >= hy) {
        let a = hx - hy;
        let r = hy;
        let total_len = 4.0 * a + TAU * r;
        var s: f32;
        if (p.x < -a) {
            let ang = atan2(p.y, p.x + a);
            if (ang < 0.0) {
                s = r * (ang + PI);
            } else {
                s = 1.5 * PI * r + 4.0 * a + r * (ang - 0.5 * PI);
            }
        } else if (p.x > a) {
            let ang = atan2(p.y, p.x - a);
            s = 0.5 * PI * r + 2.0 * a + r * (ang + 0.5 * PI);
        } else if (p.y <= 0.0) {
            s = 0.5 * PI * r + (p.x + a);
        } else {
            s = 1.5 * PI * r + 2.0 * a + (a - p.x);
        }
        return vec2<f32>(fmod_pos(s / max(1.0, total_len), 1.0), total_len);
    }

    let a = hy - hx;
    let r = hx;
    let total_len = 4.0 * a + TAU * r;
    var s: f32;
    if (p.y < -a) {
        let ang = atan2(p.y + a, p.x);
        s = a + r * (ang + PI);
    } else if (p.y > a) {
        let ang = atan2(p.y - a, p.x);
        s = 3.0 * a + PI * r + r * ang;
    } else if (p.x > 0.0) {
        s = a + PI * r + (p.y + a);
    } else if (p.y <= 0.0) {
        s = -p.y;
    } else {
        s = 3.0 * a + TAU * r + (a - p.y);
    }
    return vec2<f32>(fmod_pos(s / max(1.0, total_len), 1.0), total_len);
}

fn render_perimeter(pos: vec2<f32>, px: f32) -> vec4<f32> {
    let w = max(1.0, u.resolution_x);
    let h = max(1.0, u.resolution_y);
    let hx = w * 0.5;
    let hy = h * 0.5;
    let min_dim = min(w, h);
    let p = pos - vec2<f32>(hx, hy);

    let st = perimeter_stadium_coord(pos);
    let perim_t = st.x;
    let total_len = st.y;

    let sampled = sample_smooth_val_and_deriv(perim_t);
    let val = sampled.x;
    let color = sample_ramp(0.5 - 0.5 * cos(TAU * perim_t));

    // Bound depth strictly inside the medial spine so waves and bloom never cross the centerline.
    let max_depth_cap = min_dim * 0.42;
    let depth_scale = min(u.content_height * 0.45, max(0.0, max_depth_cap - 4.0));
    let depth = clamp(depth_scale * val + 4.0, 1.0, max_depth_cap);

    let inner_b = max(vec2<f32>(1.0), vec2<f32>(hx - depth, hy - depth));
    let corner_r = clamp(depth * 0.55, 0.0, min(inner_b.x, inner_b.y) - 0.25);

    // Positive inside the perimeter wave body, 0 on the smooth curved crest, negative in open center.
    let d_cutout = sd_rounded_box(p, inner_b, corner_r);
    let d_out = -d_cutout;

    let slope = depth_scale * sampled.y / max(1.0, total_len);
    let d_edge = d_out * perp_factor_edge(slope);
    let d_bloom = d_out * perp_factor_bloom(slope);
    let glow_margin = min(28.0 * u.bloom, max(0.0, min_dim * 0.48 - depth));

    if (d_bloom > glow_margin && d_edge > 0.5 * px) {
        return vec4<f32>(0.0);
    }

    let body_cov = aa_signed(d_edge, px);
    var body = vec4<f32>(0.0);
    if (body_cov > 0.0001) {
        let d_border = min(min(pos.x, w - pos.x), min(pos.y, h - pos.y));
        let norm_y = clamp(d_border / max(1e-4, d_border + max(0.0, d_cutout)), 0.0, 1.0);
        body = apply_grad(color, norm_y);
        body = apply_inner_effects(body, max(0.0, -d_edge), perim_t, norm_y, pos, 10.0);
    }

    var halo = vec4<f32>(0.0);
    if (u.bloom > 0.001 && glow_margin > 0.001 && d_bloom < glow_margin) {
        let edge_alpha = apply_grad(color, 1.0).a;
        let ha = bloom_falloff(d_bloom, glow_margin, 7.0 * u.bloom + 0.25) * edge_alpha;
        halo = vec4<f32>(color.rgb * (1.0 + 0.35 * u.bloom), ha);
    }

    return compose_body_and_halo(body, body_cov, halo);
}

// -----------------------------------------------------------------------------
// Style 14: Monitor — Dedicated CRT Phosphor Oscilloscope
// -----------------------------------------------------------------------------

fn render_monitor(uv: vec2<f32>, pos: vec2<f32>) -> vec4<f32> {
    let sampled = sample_smooth_val_and_deriv(uv.x);
    let val = sampled.x;
    let dv_dx = sampled.y;
    let color = sample_ramp(uv.x);
    let pos_mode = position_id();

    let inv_w = 1.0 / max(1.0, u.resolution_x);
    var base_y: f32;
    var curve_y: f32;
    var slope: f32;
    if (pos_mode == 0u) {
        base_y = 2.0;
        curve_y = val * u.content_height;
        slope = dv_dx * u.content_height * inv_w;
    } else if (pos_mode == 2u) {
        base_y = u.resolution_y - 2.0;
        curve_y = u.resolution_y - val * u.content_height;
        slope = -dv_dx * u.content_height * inv_w;
    } else {
        base_y = u.resolution_y * 0.5;
        let osc = sin(uv.x * TAU * 3.0 + u.idle_time * 3.0);
        let dosc_du = cos(uv.x * TAU * 3.0 + u.idle_time * 3.0) * TAU * 3.0;
        let amp = 0.7 + 0.3 * osc;
        curve_y = base_y - (val * amp) * u.content_height * 0.48;
        slope = -(dv_dx * amp + val * 0.3 * dosc_du) * u.content_height * 0.48 * inv_w;
    }

    let raw_d = abs(pos.y - curve_y);
    let d_core = raw_d * perp_factor_edge(slope);
    let d_phos = raw_d * perp_factor_bloom(slope);

    let beam_w = u.thickness * 3.2 + 1.0;
    let cw = max(0.0, 1.0 - d_core / (beam_w * 5.0));
    let core = exp(-d_core / beam_w) * (cw * cw);

    let phos_decay = 10.0 + 18.0 * u.bloom;
    let phos_max = phos_decay * 3.0;
    let pw = max(0.0, 1.0 - d_phos / phos_max);
    let phosphor = exp(-d_phos / phos_decay) * (pw * pw) * (0.28 + 0.35 * u.bloom);

    let scanline = 0.86 + 0.14 * sin(pos.y * PI);
    let base_d = abs(pos.y - base_y);
    let bw = max(0.0, 1.0 - base_d / 6.0);
    let baseline = exp(-base_d / 1.4) * (bw * bw) * 0.22;
    let grid_x = step(0.96, fract(uv.x * 16.0)) * baseline * 1.4;

    let energy = clamp(core * 1.1 + phosphor * 0.7 + baseline + grid_x, 0.0, 1.0) * scanline;
    if (energy <= 0.0005) {
        return vec4<f32>(0.0);
    }

    let hot_core = mix(color.rgb, vec3<f32>(1.0, 1.0, 0.96), clamp(core, 0.0, 1.0) * 0.72);
    return vec4<f32>(hot_core * (1.0 + 0.25 * u.bloom), energy * color.a);
}

// -----------------------------------------------------------------------------
// Style 15: Horizon — Dual-Layer Synthwave / Water Reflection Wave
// -----------------------------------------------------------------------------

fn render_horizon(uv: vec2<f32>, pos: vec2<f32>, px: f32) -> vec4<f32> {
    let sampled = sample_smooth_val_and_deriv(uv.x);
    let val = sampled.x;
    let dv_dx = sampled.y;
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
    let inv_w = 1.0 / max(1.0, u.resolution_x);

    // Smoothly windowed horizon hairline.
    let lw_win = max(0.0, 1.0 - abs(dy) / 8.0);
    let line_alpha = exp(-abs(dy) / 1.8) * (lw_win * lw_win) * 0.55 * color.a;
    var accum = vec4<f32>(mix(color.rgb, vec3<f32>(1.0), 0.45), line_alpha);

    if (dy <= 0.0) {
        let amp_mask = smoothstep(0.0005, 0.005, val);
        if (amp_mask > 0.0001) {
            let h_up = val * upper_span;
            let dist_up = -dy;
            let slope = dv_dx * upper_span * inv_w;
            let d_out = dist_up - h_up;
            let d_edge = d_out * perp_factor_edge(slope);
            let d_bloom = d_out * perp_factor_bloom(slope);

            if (d_bloom < glow_margin || d_edge <= 0.5 * px) {
                let body_cov = aa_signed(d_edge, px) * amp_mask;
                var sky = vec4<f32>(0.0);
                if (body_cov > 0.0001) {
                    let norm_y = clamp(dist_up / max(1.0, h_up), 0.0, 1.0);
                    sky = apply_grad(color, norm_y);
                    sky = apply_inner_effects(sky, max(0.0, -d_edge), uv.x, norm_y, pos, 9.0);
                }
                var halo = vec4<f32>(0.0);
                if (u.bloom > 0.001 && d_bloom < glow_margin) {
                    let edge_alpha = apply_grad(color, 1.0).a;
                    let amp_bloom = smoothstep(0.002, 0.03, val);
                    let ha = bloom_falloff(d_bloom, glow_margin, 6.5 * u.bloom + 0.25) * edge_alpha * amp_bloom;
                    halo = vec4<f32>(color.rgb * (1.0 + 0.35 * u.bloom), ha);
                }
                accum = blend_over(accum, compose_body_and_halo(sky, body_cov, halo));
            }
        }
    } else {
        let ripple = sin(dy * 0.65 - u.idle_time * 4.2 + uv.x * 18.0) * 0.012;
        let refl_sampled = sample_smooth_val_and_deriv(clamp(uv.x + ripple, 0.0, 1.0));
        let refl_val = refl_sampled.x;
        let amp_mask = smoothstep(0.0005, 0.005, refl_val);
        if (amp_mask > 0.0001) {
            let h_down = refl_val * lower_span;
            let slope = refl_sampled.y * lower_span * inv_w;
            let d_out = dy - h_down;
            let d_edge = d_out * perp_factor_edge(slope);
            let d_bloom = d_out * perp_factor_bloom(slope);
            let refl_margin = glow_margin * 0.65;
            let band_mask = smoothstep(0.15, 0.55, sin(dy * 0.85 - u.idle_time * 3.0) * 0.5 + 0.5);

            if (d_bloom < refl_margin || d_edge <= 0.5 * px) {
                let body_cov = aa_signed(d_edge, px) * amp_mask;
                var refl_body = vec4<f32>(0.0);
                if (body_cov > 0.0001) {
                    let norm_y = clamp(dy / max(1.0, h_down), 0.0, 1.0);
                    let refl_alpha = (1.0 - norm_y * 0.72) * (0.42 + 0.32 * band_mask) * color.a;
                    let refl_rgb = mix(color.rgb, sample_ramp(1.0 - uv.x).rgb, 0.25);
                    refl_body = vec4<f32>(refl_rgb, refl_alpha);
                }
                var halo = vec4<f32>(0.0);
                if (u.bloom > 0.001 && d_bloom < refl_margin) {
                    let amp_bloom = smoothstep(0.002, 0.03, refl_val);
                    let ha = bloom_falloff(d_bloom, refl_margin, 5.0 * u.bloom + 0.25)
                        * color.a
                        * 0.55
                        * band_mask
                        * amp_bloom;
                    halo = vec4<f32>(color.rgb, ha);
                }
                accum = blend_over(accum, compose_body_and_halo(refl_body, body_cov, halo));
            }
        }
    }

    return accum;
}

// -----------------------------------------------------------------------------
// Style 16: Ripples — Interactive Water-Drop Wave Interference (Fullscreen)
// -----------------------------------------------------------------------------

fn render_ripples(pos: vec2<f32>, px: f32) -> vec4<f32> {
    let w = max(1.0, u.resolution_x);
    let h = max(1.0, u.resolution_y);
    let min_dim = min(w, h);
    let speed = min_dim * (0.28 + 0.14 * clamp(u.content_height / h, 0.1, 1.0));
    let wavelength = max(14.0, min_dim * (0.042 + 0.028 * u.thickness));
    let wave_k = TAU / wavelength;
    let aa_soft = max(1.0, px);

    var h_sum = 0.0;
    var e_sum = 0.0;
    var grad_sum = vec2<f32>(0.0);
    var col_rgb_acc = vec3<f32>(0.0);
    var col_a_acc = 0.0;
    var col_w_acc = 0.0;

    for (var i = 0u; i < 16u; i = i + 1u) {
        let rip = u.ripples[i];
        let age = rip.z;
        let strength = rip.w;
        if (strength <= 0.001 || age < 0.0 || age >= 2.4) {
            continue;
        }

        let center = vec2<f32>(rip.x * w, rip.y * h);
        let delta = pos - center;
        let dist = length(delta);
        let r_front = age * speed;
        let sigma = max(wavelength * (0.95 + 0.35 * age), aa_soft * 4.0);
        let cutoff = sigma * 3.0;
        let dr = dist - r_front;
        if (abs(dr) >= cutoff) {
            continue;
        }

        let fade_in = smoothstep(0.0, 0.06, age);
        let fade_out = 1.0 - smoothstep(1.55, 2.4, age);
        let time_decay = exp(-age * 1.15);
        let w_cut = 1.0 - abs(dr) / cutoff;
        let inv_2s2 = 1.0 / (2.0 * sigma * sigma);
        let env = exp(-(dr * dr) * inv_2s2) * (w_cut * w_cut);
        let spread = 1.0 / sqrt(1.0 + dist / (wavelength * 2.5));

        let amp = strength * fade_in * fade_out * time_decay * spread * env;
        if (amp <= 0.0002) {
            continue;
        }

        let phase = wave_k * dr;
        let wave = cos(phase);
        let d_wave_dr = -wave_k * sin(phase) - (dr / (sigma * sigma)) * wave;

        h_sum = h_sum + amp * wave;
        e_sum = e_sum + amp;

        let dir = select(vec2<f32>(0.0), delta / max(dist, 0.001), dist > 0.001);
        grad_sum = grad_sum + dir * (amp * d_wave_dr);

        let col_t = fract(rip.x * 0.65 + rip.y * 0.35 + age * 0.14);
        let r_col = sample_ramp(0.5 - 0.5 * cos(TAU * col_t));
        let w_col = amp * (0.4 + 0.6 * abs(wave));
        col_rgb_acc = col_rgb_acc + r_col.rgb * w_col;
        col_a_acc = col_a_acc + r_col.a * w_col;
        col_w_acc = col_w_acc + w_col;
    }

    if (e_sum <= 0.0005 || col_w_acc <= 0.0001) {
        return vec4<f32>(0.0);
    }

    let base_rgb = col_rgb_acc / col_w_acc;
    let base_a = col_a_acc / col_w_acc;

    let crest = clamp(abs(h_sum) * 1.35, 0.0, 1.0);
    let slope_mag = length(grad_sum) * wavelength * 0.18;
    let caustic = pow(clamp(slope_mag, 0.0, 1.0), 1.55);

    let normal = normalize(vec3<f32>(-grad_sum.x * 16.0, -grad_sum.y * 16.0, 1.0));
    let light_dir = normalize(vec3<f32>(0.45 * cos(u.idle_time * 0.4), -0.65, 0.72));
    let spec = pow(max(0.0, dot(normal, light_dir)), 14.0)
        * (0.30 + 0.85 * u.specular_shine)
        * clamp(e_sum * 1.8, 0.0, 1.0);

    let rim = smoothstep(0.22, 0.85, crest) * u.inner_glow * 0.62;
    let halo = clamp(e_sum * 0.52 * u.bloom, 0.0, 0.65);
    let spark = calc_stardust(pos) * clamp(e_sum * 1.6, 0.0, 1.0);

    var rgb = base_rgb * (0.82 + 0.55 * crest + 0.35 * u.bloom);
    rgb = mix(rgb, min(vec3<f32>(1.0), base_rgb * 1.55 + vec3<f32>(0.25)), rim);
    rgb = rgb + vec3<f32>(0.85, 0.96, 1.0) * (caustic * 0.55 + spec + spark);

    let body_a = clamp(crest * 0.82 + caustic * 0.42 + spec * 0.45, 0.0, 1.0);
    let alpha = clamp((body_a + halo * (1.0 - body_a)) * base_a, 0.0, 1.0);
    return vec4<f32>(rgb, alpha);
}

// -----------------------------------------------------------------------------
// Style 17: Helix — Pseudo-3D DNA Double-Helix Wave (Linear: Top / Center / Bottom)
// -----------------------------------------------------------------------------

fn helix_strand_layer(
    uv_x: f32,
    pos: vec2<f32>,
    px: f32,
    y_strand: f32,
    axis_y: f32,
    env: f32,
    slope: f32,
    depth_01: f32,
    base_col: vec4<f32>,
    glow_margin: f32,
) -> vec4<f32> {
    let base_hw = u.thickness * 4.0 + 1.4;
    let hw = base_hw * (0.70 + 0.44 * depth_01);
    let raw_d = abs(pos.y - y_strand);
    let d_edge = raw_d * perp_factor_edge(slope) - hw;
    let d_bloom = raw_d * perp_factor_bloom(slope) - hw;

    if (d_bloom > glow_margin && d_edge > 0.5 * px) {
        return vec4<f32>(0.0);
    }

    let norm_y = clamp(abs(pos.y - axis_y) / max(1.0, env), 0.0, 1.0);
    let shade = 0.58 + 0.52 * depth_01;
    let alpha_depth = 0.62 + 0.38 * depth_01;
    let body_cov = aa_signed(d_edge, px);

    var body = vec4<f32>(0.0);
    if (body_cov > 0.0001) {
        let grad = apply_grad(base_col, norm_y);
        body = vec4<f32>(grad.rgb * shade, grad.a * alpha_depth);
        body = apply_inner_effects(body, max(0.0, -d_edge), uv_x, norm_y, pos, 5.5);
    }

    var halo = vec4<f32>(0.0);
    if (u.bloom > 0.001 && d_bloom < glow_margin) {
        let edge_alpha = apply_grad(base_col, norm_y).a * alpha_depth;
        let ha = bloom_falloff(d_bloom, glow_margin, 5.5 * u.bloom + 0.25) * edge_alpha;
        halo = vec4<f32>(base_col.rgb * (shade + 0.35 * u.bloom), ha);
    }

    return compose_body_and_halo(body, body_cov, halo);
}

fn render_helix(uv: vec2<f32>, pos: vec2<f32>, px: f32) -> vec4<f32> {
    let sampled = sample_smooth_val_and_deriv(uv.x);
    let val = sampled.x;
    let dv_dx = sampled.y;
    let pos_mode = position_id();

    var axis_y: f32;
    var max_amp: f32;
    if (pos_mode == 0u) {
        axis_y = u.content_height * 0.5;
        max_amp = u.content_height * 0.44;
    } else if (pos_mode == 2u) {
        axis_y = u.resolution_y - u.content_height * 0.5;
        max_amp = u.content_height * 0.44;
    } else {
        axis_y = u.resolution_y * 0.5;
        max_amp = u.content_height * 0.46;
    }

    let env = max_amp * (0.14 + 0.86 * val);
    let denv_du = max_amp * 0.86 * dv_dx;

    let turns = 3.0;
    let freq = TAU * turns;
    let phase = uv.x * freq - u.idle_time * 2.2;
    let s = sin(phase);
    let c = cos(phase);

    let y_a = axis_y + env * s;
    let y_b = axis_y - env * s;
    let inv_w = 1.0 / max(1.0, u.resolution_x);
    let slope_a = (denv_du * s + env * freq * c) * inv_w;
    let slope_b = -slope_a;

    let depth_a = 0.5 + 0.5 * c;
    let depth_b = 0.5 - 0.5 * c;
    let glow_margin = 22.0 * u.bloom;

    let col_a = sample_ramp(uv.x);
    let col_b = sample_ramp(clamp(1.0 - uv.x, 0.0, 1.0));

    let strand_a = helix_strand_layer(
        uv.x, pos, px, y_a, axis_y, env, slope_a, depth_a, col_a, glow_margin,
    );
    let strand_b = helix_strand_layer(
        uv.x, pos, px, y_b, axis_y, env, slope_b, depth_b, col_b, glow_margin,
    );

    // Base-pair rungs pinned to helix phase (8 rungs per full twist).
    var rung = vec4<f32>(0.0);
    let rung_step = PI * 0.25;
    let rung_phase = round(phase / rung_step) * rung_step;
    let rung_u = (rung_phase + u.idle_time * 2.2) / freq;
    if (rung_u >= 0.0 && rung_u <= 1.0) {
        let rung_s = sin(rung_phase);
        let rung_vis = smoothstep(0.08, 0.26, abs(rung_s));
        if (rung_vis > 0.001) {
            let rung_val = get_smooth_val(rung_u);
            let rung_env = max_amp * (0.14 + 0.86 * rung_val);
            let rung_half_y = abs(rung_env * rung_s);
            let rung_hw = max(0.9, (u.thickness * 4.0 + 1.4) * 0.34);
            let rung_x = rung_u * u.resolution_x;
            let rung_sd = sd_rounded_box(
                vec2<f32>(pos.x - rung_x, pos.y - axis_y),
                vec2<f32>(rung_hw, max(0.5, rung_half_y)),
                rung_hw * 0.6,
            );
            let rung_margin = 10.0 * u.bloom;
            if (rung_sd < rung_margin || rung_sd <= 0.5 * px) {
                let mix_t = clamp((pos.y - (axis_y - rung_half_y)) / max(1.0, 2.0 * rung_half_y), 0.0, 1.0);
                let rc_a = sample_ramp(rung_u);
                let rc_b = sample_ramp(clamp(1.0 - rung_u, 0.0, 1.0));
                let r_rgb = mix(rc_a.rgb, rc_b.rgb, mix_t);
                let r_a = mix(rc_a.a, rc_b.a, mix_t) * 0.78 * rung_vis;
                let r_cov = aa_signed(rung_sd, px);
                let r_body = vec4<f32>(r_rgb * (0.9 + 0.25 * u.inner_glow), r_a);
                let r_ha = bloom_falloff(rung_sd, rung_margin, 3.2 * u.bloom + 0.25) * r_a;
                rung = compose_body_and_halo(r_body, r_cov, vec4<f32>(r_rgb, r_ha));
            }
        }
    }

    if (c >= 0.0) {
        return blend_over(blend_over(strand_b, rung), strand_a);
    }
    return blend_over(blend_over(strand_a, rung), strand_b);
}

// -----------------------------------------------------------------------------
// Style 18: Prism — Holographic Concentric Harmonic Resonance Rings (Fullscreen)
// -----------------------------------------------------------------------------

fn render_prism(pos: vec2<f32>, px: f32) -> vec4<f32> {
    let w = max(1.0, u.resolution_x);
    let h = max(1.0, u.resolution_y);
    let min_dim = min(w, h);
    let center = vec2<f32>(w * 0.5, h * 0.5);
    let d_vec = pos - center;
    let dist = length(d_vec);
    let max_r = min(min_dim * 0.46, u.content_height * 0.52 + min_dim * 0.14);

    if (dist > max_r + 32.0 * u.bloom + 12.0) {
        return vec4<f32>(0.0);
    }

    var ang = 0.0;
    if (dist > 0.001) {
        ang = atan2(d_vec.y, d_vec.x);
    }
    let norm_ang = fmod_pos((ang + PI * 0.5 + TAU) / TAU, 1.0);
    let glow_margin = 20.0 * u.bloom;
    let base_hw = u.thickness * 3.0 + 1.3;

    // 1. Inner bass-pulsed crystalline core ring.
    let core_phase = ang * 6.0 - u.idle_time * 0.9;
    let core_amp = max_r * (0.014 + 0.024 * u.beat_energy);
    let r_core = max_r * (0.23 + 0.08 * u.beat_energy) + core_amp * cos(core_phase);
    let d_core_ds = (-core_amp * 6.0 * sin(core_phase)) / max(1.0, dist);
    let core_raw = abs(dist - r_core);
    let core_hw = base_hw * 0.9;
    let core_edge = core_raw * perp_factor_edge(d_core_ds) - core_hw;
    let core_bloom = core_raw * perp_factor_bloom(d_core_ds) - core_hw;
    let core_col = sample_ramp(0.5 - 0.5 * cos(TAU * norm_ang + u.idle_time * 0.4));

    var out_col = vec4<f32>(0.0);
    if (core_bloom < glow_margin || core_edge <= 0.5 * px) {
        let c_cov = aa_signed(core_edge, px);
        var c_body = vec4<f32>(0.0);
        if (c_cov > 0.0001) {
            c_body = vec4<f32>(mix(core_col.rgb, vec3<f32>(1.0), 0.25 + 0.25 * u.beat_energy), core_col.a);
            c_body = apply_inner_effects(c_body, max(0.0, -core_edge), norm_ang, 1.0, pos, 5.0);
        }
        let c_ha = bloom_falloff(core_bloom, glow_margin, 5.5 * u.bloom + 0.25) * core_col.a;
        out_col = compose_body_and_halo(c_body, c_cov, vec4<f32>(core_col.rgb * (1.0 + 0.35 * u.bloom), c_ha));
    }

    // 2. Midrange monotone-Hermite crystalline lobe ring + subtle glass infill.
    let s_mid = sample_smooth_val_and_deriv(norm_ang);
    let mid_base = max_r * 0.46;
    let mid_span = max_r * 0.25;
    let r_mid = mid_base + mid_span * s_mid.x;
    let d_mid_ds = (mid_span * s_mid.y / TAU) / max(1.0, dist);
    let mid_col = sample_ramp(0.5 - 0.5 * cos(TAU * norm_ang));

    // Translucent refractive glass band between core and mid lobe ring.
    if (dist > r_core && dist < r_mid) {
        let band_t = clamp((dist - r_core) / max(1.0, r_mid - r_core), 0.0, 1.0);
        let glass_a = apply_grad(mid_col, band_t).a * (0.14 + 0.22 * s_mid.x) * sin(band_t * PI);
        let glass_rgb = mix(core_col.rgb, mid_col.rgb, band_t);
        out_col = blend_over(vec4<f32>(glass_rgb, glass_a), out_col);
    }

    // Subtle 6-fold radial prismatic refraction spokes between core and outer orbit.
    let spoke_ang = abs(sin((ang - u.idle_time * 0.14) * 3.0));
    let spoke_d = spoke_ang * dist / 3.0;
    if (dist > r_core * 0.92 && dist < max_r * 0.96 && spoke_d < 8.0) {
        let spoke_w = max(0.0, 1.0 - spoke_d / 8.0);
        let spoke_a = exp(-spoke_d / 1.8) * (spoke_w * spoke_w)
            * (0.14 + 0.28 * s_mid.x + 0.18 * u.specular_shine)
            * smoothstep(r_core * 0.92, r_core * 1.15, dist)
            * (1.0 - smoothstep(max_r * 0.72, max_r * 0.96, dist))
            * mid_col.a;
        let spoke_rgb = mix(mid_col.rgb, vec3<f32>(0.92, 0.97, 1.0), 0.45);
        out_col = blend_over(out_col, vec4<f32>(spoke_rgb, spoke_a));
    }

    let mid_raw = abs(dist - r_mid);
    let mid_edge = mid_raw * perp_factor_edge(d_mid_ds) - base_hw;
    let mid_bloom = mid_raw * perp_factor_bloom(d_mid_ds) - base_hw;
    if (mid_bloom < glow_margin || mid_edge <= 0.5 * px) {
        let m_cov = aa_signed(mid_edge, px);
        var m_body = vec4<f32>(0.0);
        if (m_cov > 0.0001) {
            m_body = apply_grad(mid_col, clamp(s_mid.x, 0.0, 1.0));
            m_body = apply_inner_effects(m_body, max(0.0, -mid_edge), norm_ang, 1.0, pos, 6.0);
        }
        let m_ha = bloom_falloff(mid_bloom, glow_margin, 6.0 * u.bloom + 0.25) * mid_col.a;
        let mid_layer = compose_body_and_halo(m_body, m_cov, vec4<f32>(mid_col.rgb * (1.0 + 0.35 * u.bloom), m_ha));
        out_col = blend_over(out_col, mid_layer);
    }

    // 3. Outer chromatic-dispersion resonance ring.
    let out_norm = fmod_pos(norm_ang + 0.25 + u.idle_time * 0.03, 1.0);
    let s_out = sample_smooth_val_and_deriv(out_norm);
    let out_base = max_r * 0.76;
    let out_span = max_r * 0.16;
    let r_out = out_base + out_span * s_out.x;
    let d_out_ds = (out_span * s_out.y / TAU) / max(1.0, dist);
    let pf_out = perp_factor_edge(d_out_ds);
    let pf_out_b = perp_factor_bloom(d_out_ds);
    let out_hw = base_hw * 0.72;
    let disp = 1.6 + 3.6 * s_out.x + 2.2 * u.beat_energy;

    let d_r = abs(dist - (r_out + disp)) * pf_out - out_hw * 0.75;
    let d_g = abs(dist - r_out) * pf_out - out_hw;
    let d_b = abs(dist - (r_out - disp)) * pf_out - out_hw * 0.75;
    let d_out_b = abs(dist - r_out) * pf_out_b - (out_hw + disp * 0.5);

    if (d_out_b < glow_margin || min(d_g, min(d_r, d_b)) <= 0.5 * px) {
        let cov_r = aa_signed(d_r, px);
        let cov_g = aa_signed(d_g, px);
        let cov_b = aa_signed(d_b, px);
        let max_cov = max(cov_g, max(cov_r, cov_b));
        let out_base_col = sample_ramp(0.5 - 0.5 * cos(TAU * out_norm));

        var o_body = vec4<f32>(0.0);
        if (max_cov > 0.0001) {
            let disp_tint = vec3<f32>(
                clamp(out_base_col.r * 0.55 + 0.55 * cov_r, 0.0, 1.0),
                clamp(out_base_col.g * 0.55 + 0.55 * cov_g, 0.0, 1.0),
                clamp(out_base_col.b * 0.55 + 0.55 * cov_b, 0.0, 1.0),
            );
            let rgb = mix(out_base_col.rgb, disp_tint, 0.65);
            o_body = vec4<f32>(rgb, out_base_col.a);
            o_body = apply_inner_effects(o_body, max(0.0, -d_g), out_norm, 1.0, pos, 5.0);
        }
        let o_ha = bloom_falloff(d_out_b, glow_margin, 5.5 * u.bloom + 0.25) * out_base_col.a;
        let out_layer = compose_body_and_halo(o_body, max_cov, vec4<f32>(out_base_col.rgb * (1.0 + 0.35 * u.bloom), o_ha));
        out_col = blend_over(out_col, out_layer);
    }

    return out_col;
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
        case 11u: { out = render_nebula(pos); }
        case 12u: { out = render_lightning(in.uv, pos); }
        case 13u: { out = render_perimeter(pos, px); }
        case 14u: { out = render_monitor(in.uv, pos); }
        case 15u: { out = render_horizon(in.uv, pos, px); }
        case 16u: { out = render_ripples(pos, px); }
        case 17u: { out = render_helix(in.uv, pos, px); }
        case 18u: { out = render_prism(pos, px); }
        default: { out = render_bars(in.uv, pos, px); }
    }

    return finalize(out);
}
