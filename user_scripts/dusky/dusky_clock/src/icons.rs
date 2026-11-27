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
    Filled(&'static str),
}

fn icon_spec(name: &str) -> IconSpec {
    match name {
        // Primary Clock Tabs
        "clock" => IconSpec::Stroke("M12 22a10 10 0 100-20 10 10 0 000 20zm0-14v4l3 2"),
        "globe" | "world" => IconSpec::Stroke(
            "M12 22a10 10 0 100-20 10 10 0 000 20zM2 12h20M12 2a15.3 15.3 0 014 10 15.3 15.3 0 01-4 10 15.3 15.3 0 01-4-10 15.3 15.3 0 014-10z",
        ),
        "bell" | "alarm" => IconSpec::Stroke(
            "M18 8A6 6 0 006 8c0 7-3 9-3 9h18s-3-2-3-9m-4.27 13a2 2 0 01-3.46 0",
        ),
        "bell_off" => IconSpec::Stroke(
            "M13.73 21a2 2 0 01-3.46 0M18.63 13A17.89 17.89 0 0118 8M6.26 6.26A5.86 5.86 0 006 8c0 7-3 9-3 9h14M18 8a6 6 0 00-9.33-5M1 1l22 22",
        ),
        "stopwatch" => IconSpec::Stroke(
            "M10 2h4M12 14l3-3M12 22a8 8 0 100-16 8 8 0 000 16zM19 7l1.5-1.5",
        ),
        "timer" => IconSpec::Stroke(
            "M5 3h14M5 21h14M7 3v4a5 5 0 005 5 5 5 0 005-5V3M7 21v-4a5 5 0 015-5 5 5 0 015 5v4",
        ),

        // Playback, Lap & Snooze Controls
        "play" => IconSpec::Filled("M7 5.2v13.6a1 1 0 001.52.85l10.8-6.8a1 1 0 000-1.7L8.52 4.35A1 1 0 007 5.2z"),
        "pause" => IconSpec::Filled(
            "M6 5h4a1 1 0 011 1v12a1 1 0 01-1 1H6a1 1 0 01-1-1V6a1 1 0 011-1zm8 0h4a1 1 0 011 1v12a1 1 0 01-1 1h-4a1 1 0 01-1-1V6a1 1 0 011-1z",
        ),
        "reset" => IconSpec::Stroke(
            "M3 12a9 9 0 103-6.7L3 8m0-5v5h5",
        ),
        "lap" => IconSpec::Stroke(
            "M5 4v17M5 5h11l-2.5 4L16 13H5",
        ),
        "snooze" => IconSpec::Stroke(
            "M4 7h6l-6 6h6M14 4h6l-6 6h6M14 14h6l-6 6h6",
        ),

        // Audio
        "volume_on" => IconSpec::Stroke(
            "M11 5L6 9H2v6h4l5 4V5zm4.54 3.46a5 5 0 010 7.08m3.53-10.61a10 10 0 010 14.14",
        ),
        "volume_off" => IconSpec::Stroke(
            "M11 5L6 9H2v6h4l5 4V5zm11 4l-6 6m0-6l6 6",
        ),

        // Day / Night Cues
        "sun" => IconSpec::Stroke(
            "M12 16a4 4 0 100-8 4 4 0 000 8zm0-14v2m0 16v2M4.93 4.93l1.41 1.41m11.32 11.32l1.41 1.41M2 12h2m16 0h2M4.93 19.07l1.41-1.41m11.32-11.32l1.41-1.41",
        ),
        "moon" => IconSpec::Stroke(
            "M21 12.79A9 9 0 1111.21 3 7 7 0 0021 12.79z",
        ),

        // General UI Chrome & Actions
        "search" => IconSpec::Stroke("M11 19a8 8 0 100-16 8 8 0 000 16zm10 2l-4.35-4.35"),
        "close" => IconSpec::Stroke("M6 6l12 12M6 18L18 6"),
        "plus" => IconSpec::Stroke("M12 5v14M5 12h14"),
        "minus" => IconSpec::Stroke("M5 12h14"),
        "check" => IconSpec::Stroke("M5 13l4 4L19 7"),
        "edit" => IconSpec::Stroke(
            "M11 4H4a2 2 0 00-2 2v14a2 2 0 002 2h14a2 2 0 002-2v-7M18.5 2.5a2.12 2.12 0 013 3L12 15l-4 1 1-4 9.5-9.5z",
        ),
        "trash" => IconSpec::Stroke(
            "M3 6h18M8 6V4a1 1 0 011-1h6a1 1 0 011 1v2m2 0v14a2 2 0 01-2 2H8a2 2 0 01-2-2V6h12zM10 11v6M14 11v6",
        ),
        "chevron_left" => IconSpec::Stroke("M15 19l-7-7 7-7"),
        "chevron_right" => IconSpec::Stroke("M9 5l7 7-7 7"),
        "chevron_down" => IconSpec::Stroke("M6 9l6 6 6-6"),
        "chevron_up" => IconSpec::Stroke("M18 15l-6-6-6 6"),
        "info" => IconSpec::Stroke("M12 16v-4m0-4h.01M22 12a10 10 0 11-20 0 10 10 0 0120 0z"),
        "warning" => IconSpec::Stroke(
            "M10.29 3.86L1.82 18a2 2 0 001.71 3h16.94a2 2 0 001.71-3L13.71 3.86a2 2 0 00-3.42 0zM12 9v4m0 4h.01",
        ),
        "dot" => IconSpec::Filled("M12 12m-5 0a5 5 0 1010 0 5 5 0 10-10 0"),
        _ => IconSpec::Stroke("M12 22a10 10 0 100-20 10 10 0 000 20zm0-14v4l3 2"),
    }
}

fn build_svg_bytes(name: &str) -> Vec<u8> {
    let body = match icon_spec(name) {
        IconSpec::Stroke(path) => format!(
            r#"<path d="{path}" fill="none" stroke="white" stroke-width="1.9" stroke-linecap="round" stroke-linejoin="round"/>"#
        ),
        IconSpec::Filled(path) => format!(r#"<path d="{path}" fill="white"/>"#),
    };
    format!(r#"<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 24 24">{body}</svg>"#)
        .into_bytes()
}

pub fn render_icon<'a, Message: 'static>(
    name: &str,
    size: f32,
    color: Color,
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
        .style(move |_, _| svg::Style { color: Some(color) })
        .into()
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn embedded_svgs_are_well_formed() {
        for name in [
            "clock",
            "globe",
            "world",
            "bell",
            "alarm",
            "bell_off",
            "stopwatch",
            "timer",
            "play",
            "pause",
            "reset",
            "lap",
            "snooze",
            "volume_on",
            "volume_off",
            "sun",
            "moon",
            "search",
            "close",
            "plus",
            "minus",
            "check",
            "edit",
            "trash",
            "chevron_left",
            "chevron_right",
            "chevron_up",
            "chevron_down",
            "info",
            "warning",
            "dot",
        ] {
            let bytes = build_svg_bytes(name);
            let text = std::str::from_utf8(&bytes).unwrap();
            assert!(text.starts_with("<svg "));
            assert!(text.ends_with("</svg>"));
            assert!(text.contains("viewBox=\"0 0 24 24\""));
        }
    }
}
