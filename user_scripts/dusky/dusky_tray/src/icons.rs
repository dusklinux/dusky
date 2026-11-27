//! Embedded, font-independent icons on a consistent 24 × 24 optical grid.
//!
//! SVGs are built with explicit integer pixel dimensions matching the target
//! physical raster size so `iced_wgpu` renders them 1:1 without resampling,
//! while an optical stroke floor preserves legibility at small pixel budgets.

use iced_core::{
    Color, Element, Layout, Length, Rectangle, Size, Theme, Widget, layout, mouse, renderer, svg,
    widget::Tree,
};

const BASE_STROKE_SVG: f64 = 1.8;
const MIN_STROKE_PX: f64 = 1.15;
const MAX_STROKE_SVG: f64 = 2.4;
const HALO_STD_DEVIATION: f64 = 2.4;

fn paths(glyph: &str) -> &'static str {
    match glyph {
        "󰖩" | "󰖪" => {
            "M2.5 8a15 15 0 0 1 19 0M5.5 11.5a10.5 10.5 0 0 1 13 0M8.5 15a5.5 5.5 0 0 1 7 0M12 18.5h.01"
        }
        "󰓛" => "M9 3h6M12 3v3M18 7l2-2M12 10v4l3 2 M20 14a8 8 0 1 1-16 0 8 8 0 0 1 16 0",
        "󰈉" => "M2 12s4-6 10-6 10 6 10 6-4 6-10 6S2 12 2 12 M15 12a3 3 0 1 1-6 0 3 3 0 0 1 6 0",
        "◐" => "M4 5h16v14H4zM7 9h3v6H7zM13 9h4M13 12h4M13 15h4",
        "◑" => "M8 4l12 8-12 8z",
        "󰇚" => "M12 3v12M7 10l5 5 5-5M5 18v3h14v-3",
        "\u{F02EC}" => {
            "M9 5a3 3 0 0 1 6 0v7a3 3 0 0 1-6 0zM5 10v2a7 7 0 0 0 14 0v-2M12 19v3M9 22h6"
        }
        "\u{F02ED}" => "M9 5a3 3 0 0 1 6 0v7M5 10v2a7 7 0 0 0 12 5M12 19v3M9 22h6M3 3l18 18",
        "󰂛" => "M5 17h14l-2-3V9a5 5 0 0 0-10 0v5zM10 21h4M12 2v2M3 3l18 18",
        "󰂚" => "M5 17h14l-2-3V9a5 5 0 0 0-10 0v5zM10 21h4M12 2v2",
        "󰂯" | "󰂲" => "M7 7l10 10-5 4V3l5 4L7 17",
        "" => "M5 19C-1 6 12 3 21 3c0 12-5 18-14 14M5 21l10-10",
        "󰀄" => "M4 17a9 9 0 1 1 16 0M12 14l3.5-4.5M5 20h14M12 7h.01M6.2 13h.01M17.8 13h.01",
        "" => "M13 2L4 14h7l-1 8 10-13h-7z",
        "⏻︎" => "M12 2v10M6 5a9 9 0 1 0 12 0",
        "☁︎" => "M6 18a4 4 0 1 1 0-8 6 6 0 0 1 11-2 5 5 0 0 1 1 10z",
        "▤" => "M3 4h18v16H3zM7 8h.01M7 12h.01M7 16h.01M11 8h6M11 12h6M11 16h6",
        "▣" => "M5 5h14v14H5zM9 9h6v6H9zM9 2v3M15 2v3M9 19v3M15 19v3M2 9h3M2 15h3M19 9h3M19 15h3",
        "\u{F0156}" => "M6 6l12 12M6 18L18 6",
        "\u{F0142}" => "M7 3l12 9-12 9z",
        "\u{F0140}" => "M3 7l9 12 9-12z",
        "volume-muted" => "M3 9h4l5-4v14l-5-4H3zM3 3l18 18",
        "brightness-low" => "M15 12a3 3 0 1 1-6 0 3 3 0 0 1 6 0M12 5v1M12 18v1M5 12h1M18 12h1",
        "󰕾" => "M3 9h4l5-4v14l-5-4H3zM16 8a6 6 0 0 1 0 8M19 5a10 10 0 0 1 0 14",
        "󰃠" => {
            "M16 12a4 4 0 1 1-8 0 4 4 0 0 1 8 0M12 2v2M12 20v2M2 12h2M20 12h2M5 5l1.5 1.5M17.5 17.5L19 19M5 19l1.5-1.5M17.5 6.5L19 5"
        }
        "󰡬" => "M3 17h18M5 13a7 7 0 0 1 14 0M12 3v2M3 6l2 2M21 6l-2 2M8 21h8",
        "⇅" => "M7 3v17M3 7l4-4 4 4M17 21V4M13 17l4 4 4-4",
        _ => "M12 5v8M12 18h.01",
    }
}

fn is_filled_only(glyph: &str) -> bool {
    matches!(glyph, "\u{F0142}" | "\u{F0140}")
}

/// Optical stroke width in 24 × 24 SVG user units for an icon rasterized at
/// `physical_px × physical_px`.
///
/// Preserves the nominal 1.8-unit weight (0.075 × N physical px) for N ≥ 16,
/// enforces a 1.15 physical px minimum below that, and caps at 2.4 SVG units
/// so strokes never clip the 0..24 viewBox.
pub fn stroke_width(physical_px: u32) -> f32 {
    let n = f64::from(physical_px.max(1));
    let phys_stroke = (0.075 * n).max(MIN_STROKE_PX);
    (phys_stroke * 24.0 / n).clamp(BASE_STROKE_SVG, MAX_STROKE_SVG) as f32
}

/// Build the pixel-matched main SVG document for `glyph` at `physical_px × physical_px`.
pub fn main_svg(glyph: &'static str, physical_px: u32) -> String {
    let n = physical_px.max(1);
    let d = paths(glyph);
    if is_filled_only(glyph) {
        format!(
            r#"<svg xmlns="http://www.w3.org/2000/svg" width="{n}" height="{n}" viewBox="0 0 24 24"><path d="{d}" fill="white" stroke="none"/></svg>"#
        )
    } else {
        let sw = stroke_width(n);
        format!(
            r#"<svg xmlns="http://www.w3.org/2000/svg" width="{n}" height="{n}" viewBox="0 0 24 24"><path d="{d}" fill="none" stroke="white" stroke-width="{sw:.4}" stroke-linecap="round" stroke-linejoin="round"/></svg>"#
        )
    }
}

/// Build the phase-locked Gaussian-halo SVG document for `glyph` with an integer
/// physical core of `physical_px` and an integer physical border `halo_margin_px`
/// on each side.
pub fn halo_svg(glyph: &'static str, physical_px: u32, halo_margin_px: u32) -> String {
    let n = physical_px.max(1);
    let total = n.saturating_add(halo_margin_px.saturating_mul(2));
    let n_f = f64::from(n);
    let m_svg = 24.0 * f64::from(halo_margin_px) / n_f;
    let origin = if halo_margin_px == 0 { 0.0 } else { -m_svg };
    let vb_size = 24.0 * f64::from(total) / n_f;
    let d = paths(glyph);

    if is_filled_only(glyph) {
        format!(
            r#"<svg xmlns="http://www.w3.org/2000/svg" width="{total}" height="{total}" viewBox="{origin:.6} {origin:.6} {vb_size:.6} {vb_size:.6}"><defs><filter id="halo" filterUnits="userSpaceOnUse" x="{origin:.6}" y="{origin:.6}" width="{vb_size:.6}" height="{vb_size:.6}"><feGaussianBlur stdDeviation="{HALO_STD_DEVIATION}"/></filter></defs><path d="{d}" fill="white" stroke="none" filter="url(#halo)"/></svg>"#
        )
    } else {
        let sw = stroke_width(n);
        format!(
            r#"<svg xmlns="http://www.w3.org/2000/svg" width="{total}" height="{total}" viewBox="{origin:.6} {origin:.6} {vb_size:.6} {vb_size:.6}"><defs><filter id="halo" filterUnits="userSpaceOnUse" x="{origin:.6}" y="{origin:.6}" width="{vb_size:.6}" height="{vb_size:.6}"><feGaussianBlur stdDeviation="{HALO_STD_DEVIATION}"/></filter></defs><path d="{d}" fill="none" stroke="white" stroke-width="{sw:.4}" stroke-linecap="round" stroke-linejoin="round" filter="url(#halo)"/></svg>"#
        )
    }
}

/// Build an Iced SVG handle for the pixel-matched main icon.
pub fn main_handle(glyph: &'static str, physical_px: u32) -> svg::Handle {
    svg::Handle::from_memory(main_svg(glyph, physical_px).into_bytes())
}

/// Build an Iced SVG handle for the phase-locked Gaussian halo.
pub fn halo_handle(glyph: &'static str, physical_px: u32, halo_margin_px: u32) -> svg::Handle {
    svg::Handle::from_memory(halo_svg(glyph, physical_px, halo_margin_px).into_bytes())
}

pub fn icon<Message: 'static>(
    glyph: &'static str,
    size: f32,
    color: Option<Color>,
) -> Element<'static, Message, Theme, crate::renderer::Renderer> {
    Element::new(Icon { glyph, size, color })
}

struct Icon {
    glyph: &'static str,
    size: f32,
    color: Option<Color>,
}

impl<Message> Widget<Message, Theme, crate::renderer::Renderer> for Icon {
    fn size(&self) -> Size<Length> {
        Size::new(Length::Fixed(self.size), Length::Fixed(self.size))
    }

    fn layout(
        &mut self,
        _: &mut Tree,
        _: &crate::renderer::Renderer,
        limits: &layout::Limits,
    ) -> layout::Node {
        layout::Node::new(limits.resolve(
            Length::Fixed(self.size),
            Length::Fixed(self.size),
            Size::new(self.size, self.size),
        ))
    }

    fn draw(
        &self,
        _: &Tree,
        renderer: &mut crate::renderer::Renderer,
        _: &Theme,
        style: &renderer::Style,
        layout: Layout<'_>,
        _: mouse::Cursor,
        viewport: &Rectangle,
    ) {
        renderer.draw_icon(
            self.glyph,
            self.color.unwrap_or(style.text_color),
            layout.bounds(),
            *viewport,
        );
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn stroke_width_enforces_floor_below_16px_and_matches_base_at_hidpi() {
        assert!((stroke_width(0) - 2.4).abs() < 1e-6);
        assert!((stroke_width(11) - 2.4).abs() < 1e-6);
        for n in 12..16 {
            let sw = stroke_width(n);
            let phys = sw * n as f32 / 24.0;
            assert!(
                (phys - 1.15).abs() < 1e-4,
                "n={n}: expected 1.15 physical px, got {phys}"
            );
            assert!(sw <= 2.4 + 1e-6);
        }
        for n in [16, 17, 18, 22, 24, 32, 48, 64] {
            assert!(
                (stroke_width(n) - 1.8).abs() < 1e-6,
                "n={n}: expected exact 1.8 SVG units, got {}",
                stroke_width(n)
            );
        }
    }

    #[test]
    fn main_svg_emits_explicit_dimensions_and_triangle_fill_only() {
        let cpu = main_svg("▣", 16);
        assert!(cpu.contains(r#"width="16" height="16""#));
        assert!(cpu.contains(r#"viewBox="0 0 24 24""#));
        assert!(cpu.contains(r#"fill="none" stroke="white" stroke-width="1.8000""#));

        let close = main_svg("\u{F0156}", 12);
        assert!(close.contains(r#"width="12" height="12""#));
        assert!(close.contains(r#"stroke-width="2.3000""#));

        for tri in ["\u{F0142}", "\u{F0140}"] {
            let svg = main_svg(tri, 12);
            assert!(svg.contains(r#"width="12" height="12""#));
            assert!(svg.contains(r#"fill="white" stroke="none""#));
            assert!(!svg.contains("stroke-width"));
        }
    }

    #[test]
    fn halo_svg_phase_locks_viewbox_and_filter_bounds() {
        // Exact multiple of 3: N = 18, M = 6 -> total = 30, m_svg = 8.0, vb_size = 40.0.
        let power = halo_svg("⏻︎", 18, 6);
        assert!(power.contains(r#"width="30" height="30""#));
        assert!(power.contains(r#"viewBox="-8.000000 -8.000000 40.000000 40.000000""#));
        assert!(power.contains(
            r#"filterUnits="userSpaceOnUse" x="-8.000000" y="-8.000000" width="40.000000" height="40.000000""#
        ));
        assert!(power.contains(r#"stdDeviation="2.4""#));

        // Non-multiple of 3: N = 17, M = 6 -> total = 29.
        let cloud = halo_svg("☁︎", 17, 6);
        assert!(cloud.contains(r#"width="29" height="29""#));
        let m_svg = 24.0 * 6.0 / 17.0;
        let vb_size = 24.0 * 29.0 / 17.0;
        let expected_vb = format!(
            r#"viewBox="{:.6} {:.6} {:.6} {:.6}""#,
            -m_svg, -m_svg, vb_size, vb_size
        );
        assert!(cloud.contains(&expected_vb));
    }
}
