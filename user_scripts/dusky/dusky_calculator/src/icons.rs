//! Self-contained embedded vector icons on a 24 × 24 optical grid.
//!
//! Serves cached `iced_widget::svg::Handle` instances through a zero-allocation
//! `RwLock` read fast path with zero external icon-theme runtime dependencies.

use iced_core::Color;
use iced_widget::svg;
use std::collections::HashMap;
use std::sync::{OnceLock, RwLock};

type Element<'a, Message> =
    iced_core::Element<'a, Message, iced_core::Theme, crate::renderer::Renderer>;

enum IconSpec {
    Stroke(&'static str),
}

fn icon_spec(name: &str) -> IconSpec {
    match name {
        "close" => IconSpec::Stroke("M6 6l12 12M6 18L18 6"),
        "backspace" => {
            IconSpec::Stroke("M21 5H9l-7 7 7 7h12a2 2 0 002-2V7a2 2 0 00-2-2zm-4 4l-6 6m0-6l6 6")
        }
        "copy" => IconSpec::Stroke(
            "M9 9h10a2 2 0 012 2v8a2 2 0 01-2 2H9a2 2 0 01-2-2v-8a2 2 0 012-2zM5 15H4a2 2 0 01-2-2V5a2 2 0 012-2h8a2 2 0 012 2v1",
        ),
        "check" => IconSpec::Stroke("M5 13l4 4L19 7"),
        "history" => IconSpec::Stroke("M3 12a9 9 0 103-6.7L3 8m0-5v5h5m4-1v5l3 2"),
        "trash" => IconSpec::Stroke(
            "M3 6h18M8 6V4a1 1 0 011-1h6a1 1 0 011 1v2m2 0v14a2 2 0 01-2 2H8a2 2 0 01-2-2V6h12zM10 11v6M14 11v6",
        ),
        "undo" => IconSpec::Stroke("M9 14L4 9l5-5M4 9h10.5a5.5 5.5 0 010 11H11"),
        "redo" => IconSpec::Stroke("M15 14l5-5-5-5M20 9H9.5a5.5 5.5 0 000 11H13"),
        "chevron_down" => IconSpec::Stroke("M6 9l6 6 6-6"),
        "chevron_up" => IconSpec::Stroke("M18 15l-6-6-6 6"),
        "info" => IconSpec::Stroke("M12 16v-4m0-4h.01M22 12a10 10 0 11-20 0 10 10 0 0120 0z"),
        "warning" => IconSpec::Stroke(
            "M10.29 3.86L1.82 18a2 2 0 001.71 3h16.94a2 2 0 001.71-3L13.71 3.86a2 2 0 00-3.42 0zM12 9v4m0 4h.01",
        ),
        _ => IconSpec::Stroke(
            "M4 6a2 2 0 012-2h12a2 2 0 012 2v12a2 2 0 01-2 2H6a2 2 0 01-2-2V6zm4 6h8m-8-3h8m-8 6h5",
        ),
    }
}

fn build_svg_bytes(name: &str) -> Vec<u8> {
    let body = match icon_spec(name) {
        IconSpec::Stroke(path) => format!(
            r#"<path d="{path}" fill="none" stroke="white" stroke-width="1.9" stroke-linecap="round" stroke-linejoin="round"/>"#
        ),
    };
    format!(r#"<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 24 24">{body}</svg>"#)
        .into_bytes()
}

pub fn render_icon<'a, Message: 'static>(
    name: &str,
    size: f32,
    color: Color,
) -> Element<'a, Message> {
    render_icon_hover(name, size, color, color)
}

pub fn render_icon_hover<'a, Message: 'static>(
    name: &str,
    size: f32,
    idle_color: Color,
    hover_color: Color,
) -> Element<'a, Message> {
    static CACHE: OnceLock<RwLock<HashMap<Box<str>, svg::Handle>>> = OnceLock::new();
    let cache = CACHE.get_or_init(|| RwLock::new(HashMap::new()));

    let handle = if let Some(existing) = cache.read().unwrap().get(name) {
        existing.clone()
    } else {
        let created = svg::Handle::from_memory(build_svg_bytes(name));
        cache
            .write()
            .unwrap()
            .entry(Box::from(name))
            .or_insert(created)
            .clone()
    };

    svg(handle)
        .width(size)
        .height(size)
        .style(move |_, status| svg::Style {
            color: Some(match status {
                svg::Status::Hovered => hover_color,
                svg::Status::Idle => idle_color,
            }),
        })
        .into()
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn embedded_svgs_are_well_formed() {
        for name in [
            "close",
            "backspace",
            "copy",
            "check",
            "history",
            "trash",
            "undo",
            "redo",
            "chevron_down",
            "chevron_up",
            "info",
            "warning",
        ] {
            let bytes = build_svg_bytes(name);
            let text = std::str::from_utf8(&bytes).unwrap();
            assert!(text.starts_with("<svg "));
            assert!(text.ends_with("</svg>"));
            assert!(text.contains("viewBox=\"0 0 24 24\""));
        }
    }
}
