//! Initialize EGL only when Vulkan compositor creation fails.
//!
//! The windowing runner requires a working compositor, so fallback happens
//! here. Rendering stays with Iced's wgpu renderer; these newtypes select its
//! compositor through Iced's public traits, propagate panel opacity and glyph
//! halos, and snap vector icons onto exact 1:1 physical pixels across scales.

use iced_core::{Background, Color, Font, Pixels, Point, Rectangle, Size, Transformation};
use iced_core::{image, renderer, text};
use iced_renderer::graphics::{self, Shell, Viewport, compositor};
use std::collections::{HashMap, VecDeque};
use std::sync::OnceLock;
use std::sync::atomic::{AtomicBool, AtomicU32, Ordering};

static STARTUP: OnceLock<std::time::Instant> = OnceLock::new();
static FIRST_PRESENT: AtomicBool = AtomicBool::new(false);
static INITIAL_SCALE: AtomicU32 = AtomicU32::new(1.0_f32.to_bits());

pub fn trace_startup() {
    if std::env::var_os("DUSKY_TRAY_TRACE").is_some() {
        let _ = STARTUP.set(std::time::Instant::now());
        FIRST_PRESENT.store(true, Ordering::Relaxed);
    }
}

pub fn trace_phase(phase: &str) {
    if let Some(start) = STARTUP.get() {
        eprintln!(
            "tray {phase}: {:.1} ms",
            start.elapsed().as_secs_f64() * 1000.0
        );
    }
}

fn sanitize_scale(scale: f32) -> f32 {
    if scale.is_finite() && scale > 0.0 {
        scale
    } else {
        1.0
    }
}

/// Seed the initial Wayland scale factor discovered before window creation so
/// frame 0 snaps icons to exact physical pixels immediately.
pub fn set_initial_scale(scale: f32) {
    if scale.is_finite() && scale > 0.0 {
        INITIAL_SCALE.store(scale.to_bits(), Ordering::Relaxed);
    }
}

fn initial_scale() -> f32 {
    sanitize_scale(f32::from_bits(INITIAL_SCALE.load(Ordering::Relaxed)))
}

#[derive(Debug, Clone, Copy)]
struct SnappedIcon {
    physical_px: u32,
    halo_margin_px: u32,
    bounds: Rectangle,
    halo_bounds: Rectangle,
}

/// Return the largest `f32` logical extent `w` such that `scale * w <= phys`,
/// preventing 1-ULP upward rounding from pushing `iced_wgpu`'s `ceil(scale * w)`
/// raster allocation to `phys + 1` while keeping the shader's rounded quad at `phys`.
fn exact_logical_extent(phys: u32, scale: f32) -> f32 {
    let target = phys as f32;
    let mut logical = target / scale;
    while scale * logical > target {
        logical = logical.next_down();
    }
    logical
}

fn snap_icon_bounds(bounds: Rectangle, scale: f32) -> SnappedIcon {
    let scale = sanitize_scale(scale);
    let side = bounds.width.min(bounds.height).max(0.0);
    let physical_px = (side * scale).round().max(1.0) as u32;
    let p0x = ((bounds.x + bounds.width * 0.5) * scale - physical_px as f32 * 0.5).round();
    let p0y = ((bounds.y + bounds.height * 0.5) * scale - physical_px as f32 * 0.5).round();
    let logical_size = exact_logical_extent(physical_px, scale);

    let halo_margin_px = physical_px.div_ceil(3);
    let halo_phys = physical_px.saturating_add(halo_margin_px.saturating_mul(2));
    let halo_logical_size = exact_logical_extent(halo_phys, scale);

    SnappedIcon {
        physical_px,
        halo_margin_px,
        bounds: Rectangle {
            x: p0x / scale,
            y: p0y / scale,
            width: logical_size,
            height: logical_size,
        },
        halo_bounds: Rectangle {
            x: (p0x - halo_margin_px as f32) / scale,
            y: (p0y - halo_margin_px as f32) / scale,
            width: halo_logical_size,
            height: halo_logical_size,
        },
    }
}

#[derive(Debug, Clone, Copy, PartialEq, Eq, Hash)]
struct IconKey {
    glyph: &'static str,
    physical_px: u32,
    is_halo: bool,
}

#[derive(Default)]
struct IconCache {
    entries: HashMap<IconKey, iced_core::svg::Handle>,
    order: VecDeque<IconKey>,
}

impl IconCache {
    const MAX_ENTRIES: usize = 128;

    fn get_or_insert(
        &mut self,
        glyph: &'static str,
        physical_px: u32,
        is_halo: bool,
        build: impl FnOnce() -> iced_core::svg::Handle,
    ) -> iced_core::svg::Handle {
        let key = IconKey {
            glyph,
            physical_px,
            is_halo,
        };
        if let Some(handle) = self.entries.get(&key) {
            return handle.clone();
        }
        if self.entries.len() >= Self::MAX_ENTRIES
            && let Some(oldest) = self.order.pop_front()
        {
            self.entries.remove(&oldest);
        }
        let handle = build();
        self.entries.insert(key, handle.clone());
        self.order.push_back(key);
        handle
    }

    fn clear(&mut self) {
        self.entries.clear();
        self.order.clear();
    }

    #[cfg(test)]
    fn len(&self) -> usize {
        self.entries.len()
    }

    #[cfg(test)]
    fn has_any_halo(&self) -> bool {
        self.entries.keys().any(|key| key.is_halo)
    }
}

pub struct Renderer {
    inner: iced_wgpu::Renderer,
    opacity: f32,
    glow: f32,
    scale_factor: f32,
    glow_cache: GlowCache,
    icon_cache: IconCache,
}

struct GlowCache {
    glyphs: graphics::text::cosmic_text::SwashCache,
    paragraphs: VecDeque<(graphics::text::Paragraph, iced_core::svg::Handle, Rectangle)>,
}

impl Default for GlowCache {
    fn default() -> Self {
        Self {
            glyphs: graphics::text::cosmic_text::SwashCache::new(),
            paragraphs: VecDeque::new(),
        }
    }
}

impl GlowCache {
    fn paragraph(
        &mut self,
        paragraph: &graphics::text::Paragraph,
    ) -> (iced_core::svg::Handle, Rectangle) {
        if let Some((_, handle, bounds)) = self.paragraphs.iter().find(|(cached, _, _)| {
            cached == paragraph && mask_glyphs(cached).eq(mask_glyphs(paragraph))
        }) {
            return (handle.clone(), *bounds);
        }
        // Rasterize the already shaped text using Iced's exact fonts. Merge
        // contiguous horizontal runs of equal-alpha pixels into paths, then
        // let resvg cache a true Gaussian blur. Color and intensity do not
        // change the underlying mask.
        use std::fmt::Write as _;
        fn flush_run(paths: &mut std::collections::BTreeMap<u8, String>, run: (i32, i32, i32, u8)) {
            let (rx, ry, rlen, ralpha) = run;
            let _ = write!(
                paths.entry(ralpha).or_default(),
                "M{rx} {ry}h{rlen}v1h-{rlen}z"
            );
        }
        let mut paths = std::collections::BTreeMap::<u8, String>::new();
        let mut min_x = 0;
        let mut min_y = 0;
        let mut max_x = 1;
        let mut max_y = 1;
        let mut active_run: Option<(i32, i32, i32, u8)> = None;
        paragraph.buffer().draw(
            graphics::text::font_system()
                .write()
                .expect("Write font system")
                .raw(),
            &mut self.glyphs,
            graphics::text::cosmic_text::Color::rgb(255, 255, 255),
            |x, y, _, _, color| {
                let alpha = color.a();
                if alpha == 0 {
                    return;
                }
                min_x = min_x.min(x);
                min_y = min_y.min(y);
                max_x = max_x.max(x + 1);
                max_y = max_y.max(y + 1);
                if let Some((rx, ry, rlen, ralpha)) = active_run
                    && y == ry
                    && alpha == ralpha
                    && x == rx + rlen
                {
                    active_run = Some((rx, ry, rlen + 1, ralpha));
                } else {
                    if let Some(prev) = active_run {
                        flush_run(&mut paths, prev);
                    }
                    active_run = Some((x, y, 1, alpha));
                }
            },
        );
        if let Some(last) = active_run {
            flush_run(&mut paths, last);
        }
        let bounds = Rectangle {
            x: (min_x - 8) as f32,
            y: (min_y - 8) as f32,
            width: (max_x - min_x + 16) as f32,
            height: (max_y - min_y + 16) as f32,
        };
        let mut svg = format!(
            r#"<svg xmlns="http://www.w3.org/2000/svg" viewBox="{} {} {} {}"><defs><filter id="halo" filterUnits="userSpaceOnUse" x="{}" y="{}" width="{}" height="{}"><feGaussianBlur stdDeviation="2"/></filter></defs><g fill="white" filter="url(#halo)">"#,
            bounds.x,
            bounds.y,
            bounds.width,
            bounds.height,
            bounds.x,
            bounds.y,
            bounds.width,
            bounds.height
        );
        for (alpha, path) in paths {
            let _ = write!(
                svg,
                r#"<path opacity="{}" d="{path}"/>"#,
                f32::from(alpha) / 255.0
            );
        }
        svg.push_str("</g></svg>");
        let handle = iced_core::svg::Handle::from_memory(svg.into_bytes());
        // Bound retained clock/slider history; repeated frames use one cached mask.
        if self.paragraphs.len() == 32 {
            self.paragraphs.pop_front();
        }
        self.paragraphs
            .push_back((paragraph.clone(), handle.clone(), bounds));
        (handle, bounds)
    }
}

// Iced's Paragraph equality compares layout properties, not text content.
// Match the exact raster inputs too: equal-width digits must never share a
// stale mask. Iterators avoid allocating or reshaping text on cache hits.
fn mask_glyphs(
    paragraph: &graphics::text::Paragraph,
) -> impl Iterator<Item = (graphics::text::cosmic_text::CacheKey, i32, i32, u8)> + '_ {
    paragraph.buffer().layout_runs().flat_map(|run| {
        run.glyphs.iter().map(move |glyph| {
            let physical = glyph.physical((0.0, 0.0), 1.0);
            (
                physical.cache_key,
                physical.x,
                run.line_y as i32 + physical.y,
                glyph.color_opt.map_or(255, |color| color.a()),
            )
        })
    })
}

impl Renderer {
    fn sync_scale_factor(&mut self, scale: f32) -> bool {
        let scale = sanitize_scale(scale);
        if scale.to_bits() != self.scale_factor.to_bits() {
            self.scale_factor = scale;
            self.icon_cache.clear();
            return true;
        }
        false
    }

    #[cfg(test)]
    pub fn set_scale_factor(&mut self, scale: f32) {
        let _ = self.sync_scale_factor(scale);
    }

    pub fn with_opacity(&mut self, opacity: f32, draw: impl FnOnce(&mut Self)) {
        let previous = self.opacity;
        self.opacity *= opacity;
        draw(self);
        self.opacity = previous;
    }

    pub fn with_glow(&mut self, strength: f32, draw: impl FnOnce(&mut Self)) {
        let previous = self.glow;
        self.glow = strength;
        draw(self);
        self.glow = previous;
    }

    fn glow_paragraph(
        &mut self,
        paragraph: &graphics::text::Paragraph,
        position: Point,
        color: Color,
        clip: Rectangle,
    ) {
        if self.glow <= 0.0 {
            return;
        }
        use iced_core::svg::Renderer as _;
        let (handle, bounds) = self.glow_cache.paragraph(paragraph);
        self.inner.draw_svg(
            iced_core::svg::Svg::new(handle)
                .color(color)
                .opacity(color.a * self.glow * 0.5544),
            Rectangle {
                x: position.x + bounds.x,
                y: position.y + bounds.y,
                ..bounds
            },
            clip,
        );
    }

    pub fn draw_icon(
        &mut self,
        glyph: &'static str,
        color: Color,
        bounds: Rectangle,
        clip: Rectangle,
    ) {
        let effective_opacity = self.opacity * color.a;
        if effective_opacity <= 0.0 || bounds.width <= 0.0 || bounds.height <= 0.0 {
            return;
        }
        use iced_core::svg::Renderer as _;
        let snapped = snap_icon_bounds(bounds, self.scale_factor);
        let tint = Color { a: 1.0, ..color };
        if self.glow > 0.0 {
            let halo_handle =
                self.icon_cache
                    .get_or_insert(glyph, snapped.physical_px, true, || {
                        crate::icons::halo_handle(
                            glyph,
                            snapped.physical_px,
                            snapped.halo_margin_px,
                        )
                    });
            self.inner.draw_svg(
                iced_core::svg::Svg::new(halo_handle)
                    .color(tint)
                    .opacity(effective_opacity * self.glow * 0.5544),
                snapped.halo_bounds,
                clip,
            );
        }
        let main_handle = self
            .icon_cache
            .get_or_insert(glyph, snapped.physical_px, false, || {
                crate::icons::main_handle(glyph, snapped.physical_px)
            });
        self.inner.draw_svg(
            iced_core::svg::Svg::new(main_handle)
                .color(tint)
                .opacity(effective_opacity),
            snapped.bounds,
            clip,
        );
    }

    fn fade_color(&self, color: Color) -> Color {
        Color {
            a: color.a * self.opacity,
            ..color
        }
    }
}

pub struct Compositor {
    inner: iced_wgpu::window::Compositor,
    click_away: Option<crate::click_away::Guard>,
    shell: Shell,
}

impl Drop for Compositor {
    fn drop(&mut self) {
        self.click_away.take();
    }
}

impl compositor::Default for Renderer {
    type Compositor = Compositor;
}

impl graphics::Compositor for Compositor {
    type Renderer = Renderer;
    type Surface = wgpu::Surface<'static>;

    async fn with_backend(
        settings: graphics::Settings,
        display: impl compositor::Display + Clone,
        window: impl compositor::Window + Clone,
        shell: Shell,
        backend: Option<&str>,
    ) -> Result<Self, graphics::Error> {
        // Preserve Iced's exact behavior for explicit backend preferences.
        if backend.is_some() || std::env::var_os("WGPU_BACKEND").is_some() {
            return iced_wgpu::window::Compositor::with_backend(
                settings,
                display,
                window,
                shell.clone(),
                backend,
            )
            .await
            .map(|inner| Self {
                inner,
                click_away: None,
                shell,
            });
        }

        let mut settings = iced_wgpu::Settings::from(settings);
        if let Some(mode) = iced_wgpu::settings::present_mode_from_env() {
            settings.present_mode = mode;
        }
        settings.backends = wgpu::Backends::VULKAN;
        match iced_wgpu::window::Compositor::request(settings, Some(window.clone()), shell.clone())
            .await
        {
            Ok(inner) => Ok(Self {
                inner,
                click_away: None,
                shell,
            }),
            Err(vulkan_error) => {
                // The failed request has dropped its instance/surface/device.
                // Do not mutate the environment now that workers are running.
                eprintln!("Vulkan initialization failed ({vulkan_error}); trying Wayland EGL");
                settings.backends = wgpu::Backends::GL;
                iced_wgpu::window::Compositor::request(settings, Some(window), shell.clone())
                    .await
                    .map(|inner| Self {
                        inner,
                        click_away: None,
                        shell,
                    })
                    .map_err(|gl_error| {
                        graphics::Error::List(vec![vulkan_error.into(), gl_error.into()])
                    })
            }
        }
    }

    fn create_renderer(&self) -> Renderer {
        Renderer {
            inner: self.inner.create_renderer(),
            opacity: 1.0,
            glow: 0.0,
            scale_factor: initial_scale(),
            glow_cache: GlowCache::default(),
            icon_cache: IconCache::default(),
        }
    }

    fn create_surface<W: compositor::Window + Clone>(
        &mut self,
        window: W,
        width: u32,
        height: u32,
    ) -> Self::Surface {
        self.click_away = Some(
            crate::click_away::Guard::new(window.clone()).unwrap_or_else(|error| {
                eprintln!("Could not initialize click-away: {error}");
                std::process::exit(1);
            }),
        );
        self.inner.create_surface(window, width, height)
    }

    fn configure_surface(&mut self, surface: &mut Self::Surface, width: u32, height: u32) {
        self.inner.configure_surface(surface, width, height);
    }

    fn information(&self) -> compositor::Information {
        self.inner.information()
    }

    fn present(
        &mut self,
        renderer: &mut Renderer,
        surface: &mut Self::Surface,
        viewport: &Viewport,
        background: Color,
        on_pre_present: impl FnOnce(),
    ) -> Result<(), compositor::SurfaceError> {
        if renderer.sync_scale_factor(viewport.scale_factor()) {
            self.shell.request_redraw();
        }
        let result = self.inner.present(
            &mut renderer.inner,
            surface,
            viewport,
            background,
            on_pre_present,
        );
        if result.is_ok()
            && let Some(grab) = self.click_away.as_mut()
        {
            grab.activate();
        }
        if result.is_ok()
            && FIRST_PRESENT.swap(false, Ordering::Relaxed)
            && let Some(start) = STARTUP.get()
        {
            eprintln!(
                "tray first-present: {:.1} ms",
                start.elapsed().as_secs_f64() * 1000.0
            );
        }
        result
    }

    fn screenshot(
        &mut self,
        renderer: &mut Renderer,
        viewport: &Viewport,
        background: Color,
    ) -> Vec<u8> {
        let _ = renderer.sync_scale_factor(viewport.scale_factor());
        self.inner
            .screenshot(&mut renderer.inner, viewport, background)
    }
}

impl iced_core::Renderer for Renderer {
    fn start_layer(&mut self, bounds: Rectangle) {
        self.inner.start_layer(bounds);
    }

    fn end_layer(&mut self) {
        self.inner.end_layer();
    }

    fn start_transformation(&mut self, transformation: Transformation) {
        self.inner.start_transformation(transformation);
    }

    fn end_transformation(&mut self) {
        self.inner.end_transformation();
    }

    fn fill_quad(&mut self, mut quad: renderer::Quad, background: impl Into<Background>) {
        let mut background = background.into();
        if self.opacity < 1.0 {
            quad.border.color = self.fade_color(quad.border.color);
            quad.shadow.color = self.fade_color(quad.shadow.color);
            background = match background {
                Background::Color(color) => Background::Color(self.fade_color(color)),
                Background::Gradient(gradient) => {
                    Background::Gradient(gradient.scale_alpha(self.opacity))
                }
            };
        }
        self.inner.fill_quad(quad, background);
    }

    fn reset(&mut self, bounds: Rectangle) {
        self.inner.reset(bounds);
    }

    fn allocate_image(
        &mut self,
        handle: &image::Handle,
        callback: impl FnOnce(Result<image::Allocation, image::Error>) + Send + 'static,
    ) {
        self.inner.allocate_image(handle, callback);
    }
}

impl text::Renderer for Renderer {
    type Font = Font;
    type Paragraph = <iced_wgpu::Renderer as text::Renderer>::Paragraph;
    type Editor = <iced_wgpu::Renderer as text::Renderer>::Editor;

    const ICON_FONT: Font = <iced_wgpu::Renderer as text::Renderer>::ICON_FONT;
    const CHECKMARK_ICON: char = <iced_wgpu::Renderer as text::Renderer>::CHECKMARK_ICON;
    const ARROW_DOWN_ICON: char = <iced_wgpu::Renderer as text::Renderer>::ARROW_DOWN_ICON;
    const SCROLL_UP_ICON: char = <iced_wgpu::Renderer as text::Renderer>::SCROLL_UP_ICON;
    const SCROLL_DOWN_ICON: char = <iced_wgpu::Renderer as text::Renderer>::SCROLL_DOWN_ICON;
    const SCROLL_LEFT_ICON: char = <iced_wgpu::Renderer as text::Renderer>::SCROLL_LEFT_ICON;
    const SCROLL_RIGHT_ICON: char = <iced_wgpu::Renderer as text::Renderer>::SCROLL_RIGHT_ICON;
    const ICED_LOGO: char = <iced_wgpu::Renderer as text::Renderer>::ICED_LOGO;

    fn default_font(&self) -> Font {
        self.inner.default_font()
    }

    fn default_size(&self) -> Pixels {
        self.inner.default_size()
    }

    fn fill_paragraph(
        &mut self,
        paragraph: &Self::Paragraph,
        position: Point,
        color: Color,
        clip: Rectangle,
    ) {
        let color = self.fade_color(color);
        self.glow_paragraph(paragraph, position, color, clip);
        self.inner.fill_paragraph(paragraph, position, color, clip);
    }

    fn fill_editor(
        &mut self,
        editor: &Self::Editor,
        position: Point,
        color: Color,
        clip: Rectangle,
    ) {
        self.inner
            .fill_editor(editor, position, self.fade_color(color), clip);
    }

    fn fill_text(
        &mut self,
        text: text::Text<String>,
        position: Point,
        color: Color,
        clip: Rectangle,
    ) {
        let color = self.fade_color(color);
        if self.glow > 0.0 {
            use iced_core::text::Paragraph as _;
            let paragraph = graphics::text::Paragraph::with_text(text.as_ref());
            let mut origin = position;
            origin.x -= match text.align_x {
                text::Alignment::Center => paragraph.min_bounds().width / 2.0,
                text::Alignment::Right => paragraph.min_bounds().width,
                _ => 0.0,
            };
            origin.y -= match text.align_y {
                iced_core::alignment::Vertical::Center => paragraph.min_bounds().height / 2.0,
                iced_core::alignment::Vertical::Bottom => paragraph.min_bounds().height,
                _ => 0.0,
            };
            self.glow_paragraph(&paragraph, origin, color, clip);
        }
        self.inner.fill_text(text, position, color, clip);
    }
}

impl renderer::Headless for Renderer {
    async fn new(font: Font, size: Pixels, backend: Option<&str>) -> Option<Self> {
        <iced_wgpu::Renderer as renderer::Headless>::new(font, size, backend)
            .await
            .map(|inner| Self {
                inner,
                opacity: 1.0,
                glow: 0.0,
                scale_factor: 1.0,
                glow_cache: GlowCache::default(),
                icon_cache: IconCache::default(),
            })
    }

    fn name(&self) -> String {
        renderer::Headless::name(&self.inner)
    }

    fn screenshot(&mut self, size: Size<u32>, scale: f32, background: Color) -> Vec<u8> {
        let _ = self.sync_scale_factor(scale);
        renderer::Headless::screenshot(&mut self.inner, size, scale, background)
    }
}

impl iced_core::svg::Renderer for Renderer {
    fn measure_svg(&self, handle: &iced_core::svg::Handle) -> Size<u32> {
        self.inner.measure_svg(handle)
    }

    fn draw_svg(&mut self, mut svg: iced_core::svg::Svg, bounds: Rectangle, clip: Rectangle) {
        svg.opacity *= self.opacity;
        self.inner.draw_svg(svg, bounds, clip);
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn paragraph(content: &str) -> graphics::text::Paragraph {
        use iced_core::text::Paragraph as _;
        graphics::text::Paragraph::with_text(text::Text {
            content,
            bounds: Size::new(240.0, 60.0),
            size: Pixels(38.0),
            line_height: text::LineHeight::default(),
            font: Font::MONOSPACE,
            align_x: text::Alignment::Default,
            align_y: iced_core::alignment::Vertical::Top,
            shaping: text::Shaping::Advanced,
            wrapping: text::Wrapping::None,
        })
    }

    #[test]
    fn sanitize_scale_rejects_non_positive_and_non_finite() {
        assert_eq!(sanitize_scale(1.0), 1.0);
        assert_eq!(sanitize_scale(128.0 / 120.0), 128.0 / 120.0);
        assert_eq!(sanitize_scale(0.0), 1.0);
        assert_eq!(sanitize_scale(-1.5), 1.0);
        assert_eq!(sanitize_scale(f32::NAN), 1.0);
        assert_eq!(sanitize_scale(f32::INFINITY), 1.0);
    }

    #[test]
    fn icon_snapping_guarantees_exact_raster_and_quad_dimensions_across_scales() {
        let scales = [
            1.0_f32,
            128.0 / 120.0,
            1.0666667,
            1.1,
            1.25,
            160.0 / 120.0,
            1.3333334,
            1.5,
            1.6,
            1.75,
            2.0,
            3.0,
        ];
        let sizes = [11.0_f32, 12.0, 15.0, 16.0, 17.0, 22.0];
        let origins = [0.0_f32, 3.5, 6.5, 9.5, 18.6, 30.6, 89.8, 149.0, 255.4];

        // Explicitly verify the IEEE-754 N = 19, s = 16/15 upward-rounding trap
        // and all integer physical sizes 1..=128 across every tested scale.
        for scale in scales {
            for phys in 1_u32..=128 {
                let w = exact_logical_extent(phys, scale);
                assert_eq!(
                    (scale * w).ceil() as u32,
                    phys,
                    "ceil(scale * w) overflowed for phys={phys}, scale={scale}"
                );
            }
        }

        // Direct test of N = 19 at s = 128/120 where naive 19.0 / s * s > 19.0.
        let s16_15 = 128.0_f32 / 120.0;
        let snapped_19 = snap_icon_bounds(
            Rectangle::new(Point::new(18.6, 9.5), Size::new(17.8125, 17.8125)),
            s16_15,
        );
        assert_eq!(snapped_19.physical_px, 19);
        assert_eq!((s16_15 * snapped_19.bounds.width).ceil() as u32, 19);
        assert_eq!(
            ((s16_15 * (snapped_19.bounds.x + snapped_19.bounds.width)).round()
                - (s16_15 * snapped_19.bounds.x).round()) as u32,
            19
        );

        for scale in scales {
            for size in sizes {
                for ox in origins {
                    for oy in origins {
                        let raw = Rectangle::new(Point::new(ox, oy), Size::new(size, size));
                        let snapped = snap_icon_bounds(raw, scale);

                        assert_eq!(
                            (scale * snapped.bounds.width).ceil() as u32,
                            snapped.physical_px,
                            "raster width mismatch at scale={scale}, size={size}, origin=({ox},{oy})"
                        );
                        assert_eq!(
                            (scale * snapped.bounds.height).ceil() as u32,
                            snapped.physical_px,
                            "raster height mismatch at scale={scale}, size={size}, origin=({ox},{oy})"
                        );

                        let qx0 = (scale * snapped.bounds.x).round();
                        let qx1 = (scale * (snapped.bounds.x + snapped.bounds.width)).round();
                        let qy0 = (scale * snapped.bounds.y).round();
                        let qy1 = (scale * (snapped.bounds.y + snapped.bounds.height)).round();
                        assert_eq!(
                            (qx1 - qx0) as u32,
                            snapped.physical_px,
                            "quad width mismatch at scale={scale}, size={size}, origin=({ox},{oy})"
                        );
                        assert_eq!(
                            (qy1 - qy0) as u32,
                            snapped.physical_px,
                            "quad height mismatch at scale={scale}, size={size}, origin=({ox},{oy})"
                        );

                        let drift_x = ((snapped.bounds.x + snapped.bounds.width * 0.5)
                            - (ox + size * 0.5))
                            * scale;
                        let drift_y = ((snapped.bounds.y + snapped.bounds.height * 0.5)
                            - (oy + size * 0.5))
                            * scale;
                        assert!(
                            drift_x.abs() <= 0.5 + 1e-3 && drift_y.abs() <= 0.5 + 1e-3,
                            "center drift ({drift_x}, {drift_y}) exceeded 0.5 px at scale={scale}"
                        );

                        assert_eq!(snapped.halo_margin_px, snapped.physical_px.div_ceil(3));
                        let halo_phys = snapped.physical_px + 2 * snapped.halo_margin_px;
                        assert_eq!((scale * snapped.halo_bounds.width).ceil() as u32, halo_phys);
                        assert_eq!(
                            (scale * snapped.halo_bounds.height).ceil() as u32,
                            halo_phys
                        );
                        let hx0 = (scale * snapped.halo_bounds.x).round();
                        let hx1 =
                            (scale * (snapped.halo_bounds.x + snapped.halo_bounds.width)).round();
                        let hy0 = (scale * snapped.halo_bounds.y).round();
                        let hy1 =
                            (scale * (snapped.halo_bounds.y + snapped.halo_bounds.height)).round();
                        assert_eq!((hx1 - hx0) as u32, halo_phys);
                        assert_eq!((hy1 - hy0) as u32, halo_phys);
                        assert_eq!((qx0 - hx0) as u32, snapped.halo_margin_px);
                        assert_eq!((qy0 - hy0) as u32, snapped.halo_margin_px);
                    }
                }
            }
        }
    }

    #[test]
    fn icon_cache_reuses_handles_separates_sizes_bounds_capacity_and_clears() {
        let mut cache = IconCache::default();
        let close_12 = cache.get_or_insert("\u{F0156}", 12, false, || {
            crate::icons::main_handle("\u{F0156}", 12)
        });
        let close_12_again =
            cache.get_or_insert("\u{F0156}", 12, false, || panic!("must hit cache"));
        assert_eq!(close_12.id(), close_12_again.id());

        let close_15 = cache.get_or_insert("\u{F0156}", 15, false, || {
            crate::icons::main_handle("\u{F0156}", 15)
        });
        assert_ne!(close_12.id(), close_15.id());
        assert!(!cache.has_any_halo());

        let power_halo =
            cache.get_or_insert("⏻︎", 18, true, || crate::icons::halo_handle("⏻︎", 18, 6));
        let power_main =
            cache.get_or_insert("⏻︎", 18, false, || crate::icons::main_handle("⏻︎", 18));
        assert_ne!(power_halo.id(), power_main.id());
        assert!(cache.has_any_halo());

        for px in 10..200 {
            let _ = cache.get_or_insert("▣", px, false, || crate::icons::main_handle("▣", px));
        }
        assert_eq!(cache.len(), IconCache::MAX_ENTRIES);

        cache.clear();
        assert_eq!(cache.len(), 0);
        assert!(!cache.has_any_halo());
    }

    #[test]
    fn glow_cache_distinguishes_equal_width_digits_and_reuses_identical_masks() {
        let mut cache = GlowCache::default();
        for (before, after) in [("08:40", "08:41"), ("80", "81")] {
            let before = paragraph(before);
            let after = paragraph(after);
            use iced_core::text::Paragraph as _;
            assert_eq!(
                before.min_bounds(),
                after.min_bounds(),
                "fixture must use equal-width digits"
            );
            let old = cache.paragraph(&before).0;
            let new = cache.paragraph(&after).0;
            assert_ne!(old, new, "changed digits must get a new glow mask");
            assert_eq!(
                new,
                cache
                    .paragraph(&paragraph(after.buffer().lines[0].text()))
                    .0
            );
            assert_eq!(old, cache.paragraph(&before).0);
        }
        assert_eq!(cache.paragraphs.len(), 4);
        let mut masks = std::collections::HashSet::new();
        for value in 0..=100 {
            let mask = cache.paragraph(&paragraph(&value.to_string())).0;
            assert!(
                masks.insert(mask.id()),
                "slider value {value} must have a distinct mask"
            );
        }
        assert_eq!(cache.paragraphs.len(), 32, "mask history stays bounded");
    }

    #[test]
    #[ignore = "requires a working Vulkan or Wayland EGL adapter"]
    fn updated_glow_pixels_match_a_fresh_mask() {
        use iced_core::{Renderer as _, renderer::Headless as _, text::Renderer as _};
        let mut renderer = iced_futures::futures::executor::block_on(Renderer::new(
            Font::MONOSPACE,
            Pixels(38.0),
            None,
        ))
        .expect("a render adapter is required for this pixel test");
        let render = |renderer: &mut Renderer, caption: &str, scale: f32| {
            let paragraph = paragraph(caption);
            let viewport = Rectangle::with_size(Size::new(260.0, 80.0));
            renderer.reset(viewport);
            renderer.with_glow(1.0, |renderer| {
                renderer.fill_paragraph(
                    &paragraph,
                    Point::new(10.0, 10.0),
                    Color::from_rgb(0.5, 0.7, 0.9),
                    viewport,
                );
            });
            renderer.screenshot(
                Size::new((260.0 * scale).ceil() as u32, (80.0 * scale).ceil() as u32),
                scale,
                Color::BLACK,
            )
        };
        for scale in [1.0, 1.6, 2.0] {
            for (before, after) in [
                ("08:40", "08:41"),
                ("09:59", "10:00"),
                ("0", "1"),
                ("80", "81"),
                ("100", "99"),
                ("99", "100"),
            ] {
                let old = render(&mut renderer, before, scale);
                let updated = render(&mut renderer, after, scale);
                assert_ne!(old, updated);
                renderer.glow_cache = GlowCache::default();
                let fresh = render(&mut renderer, after, scale);
                assert_eq!(
                    updated, fresh,
                    "updated {after} must have no stale {before} glow at scale {scale}"
                );
            }
        }
    }

    #[test]
    #[ignore = "requires a working Vulkan or Wayland EGL adapter"]
    fn rendered_glow_preserves_zero_and_increases_glyph_edge_light() {
        use iced_core::{Element, Layout, Theme, layout, mouse, widget::Tree};
        use iced_core::{Renderer as _, renderer::Headless as _};
        let mut renderer = iced_futures::futures::executor::block_on(Renderer::new(
            Font::DEFAULT,
            Pixels(20.0),
            None,
        ))
        .expect("a render adapter is required for this pixel test");
        let size = Size::new(160, 60);
        let viewport = Rectangle::with_size(Size::new(160.0, 60.0));
        let mut render = |strength: Option<f32>| {
            let content: Element<'_, (), Theme, Renderer> = iced_widget::row![
                iced_widget::text("100")
                    .size(20)
                    .color(Color::from_rgb(0.5, 0.7, 0.9)),
                crate::icons::icon("󰕾", 24.0, Some(Color::from_rgb(0.5, 0.7, 0.9))),
            ]
            .spacing(16)
            .into();
            let mut content = match strength {
                Some(strength) => crate::appearance::glow(content, strength),
                None => content,
            };
            let mut tree = Tree::new(&content);
            let node = content
                .as_widget_mut()
                .layout(
                    &mut tree,
                    &renderer,
                    &layout::Limits::new(Size::ZERO, viewport.size()),
                )
                .move_to(Point::new(20.0, 20.0));
            renderer.reset(viewport);
            content.as_widget().draw(
                &tree,
                &mut renderer,
                &Theme::Dark,
                &renderer::Style::default(),
                Layout::new(&node),
                mouse::Cursor::Unavailable,
                &viewport,
            );
            renderer.screenshot(size, 1.0, Color::BLACK)
        };
        let plain = render(None);
        let zero = render(Some(0.0));
        assert_eq!(plain, zero, "zero must preserve every original pixel");
        let half = render(Some(0.5));
        let full = render(Some(1.0));
        assert_eq!(
            renderer.glow_cache.paragraphs.len(),
            1,
            "changing intensity must reuse the text mask"
        );
        let energy = |pixels: &[u8]| -> u64 {
            pixels
                .as_chunks::<4>()
                .0
                .iter()
                .map(|pixel| pixel[..3].iter().map(|v| u64::from(*v)).sum::<u64>())
                .sum()
        };
        assert!(energy(&zero) < energy(&half));
        assert!(energy(&half) < energy(&full));
        // Confirm light radiates into background pixels rather than only
        // brightening the existing opaque glyph interiors.
        let edge_pixels = plain
            .as_chunks::<4>()
            .0
            .iter()
            .zip(full.as_chunks::<4>().0.iter())
            .filter(|(before, after)| before[..3] == [0, 0, 0] && after[..3] != [0, 0, 0])
            .count();
        assert!(edge_pixels > 0);
        eprintln!(
            "glow pixel test: RGB sums 0/50/100 = {}/{}/{}, {} newly lit edge pixels",
            energy(&zero),
            energy(&half),
            energy(&full),
            edge_pixels
        );
    }

    #[test]
    #[ignore = "requires a working Vulkan or Wayland EGL adapter"]
    fn snapped_symmetric_icons_render_symmetrically_across_fractional_scales() {
        use iced_core::{Renderer as _, renderer::Headless as _};
        let mut renderer = iced_futures::futures::executor::block_on(Renderer::new(
            Font::DEFAULT,
            Pixels(16.0),
            None,
        ))
        .expect("a render adapter is required for this pixel test");

        let viewport = Rectangle::with_size(Size::new(80.0, 80.0));
        let cases: [(&'static str, f32, Point, bool); 5] = [
            ("\u{F0156}", 12.0, Point::new(6.5, 6.5), true),
            ("\u{F0156}", 15.0, Point::new(6.5, 6.5), true),
            ("▣", 15.0, Point::new(9.5, 9.5), true),
            ("󰃠", 17.0, Point::new(18.6, 3.5), true),
            ("⏻︎", 17.0, Point::new(9.5, 9.5), false),
        ];

        for scale in [1.0_f32, 128.0 / 120.0, 1.25, 1.5, 2.0] {
            renderer.set_scale_factor(scale);
            let phys_w = (viewport.width * scale).ceil() as u32;
            let phys_h = (viewport.height * scale).ceil() as u32;

            // Zero-opacity draw must preserve every background pixel.
            renderer.reset(viewport);
            renderer.with_opacity(0.0, |r| {
                r.draw_icon(
                    "▣",
                    Color::WHITE,
                    Rectangle::new(Point::new(9.5, 9.5), Size::new(15.0, 15.0)),
                    viewport,
                );
            });
            let blank = renderer.screenshot(Size::new(phys_w, phys_h), scale, Color::BLACK);
            assert!(
                blank.as_chunks::<4>().0.iter().all(|p| p[..3] == [0, 0, 0]),
                "zero opacity must not light any pixel at scale {scale}"
            );

            let to_linear = |byte: u8| -> f32 {
                let v = f32::from(byte) / 255.0;
                if graphics::color::GAMMA_CORRECTION {
                    if v <= 0.04045 {
                        v / 12.92
                    } else {
                        ((v + 0.055) / 1.055).powf(2.4)
                    }
                } else {
                    v
                }
            };

            for (glyph, size, origin, check_vertical) in cases {
                let bounds = Rectangle::new(origin, Size::new(size, size));
                let snapped = snap_icon_bounds(bounds, scale);
                let x0 = (scale * snapped.bounds.x).round() as usize;
                let y0 = (scale * snapped.bounds.y).round() as usize;
                let n = snapped.physical_px as usize;

                renderer.reset(viewport);
                renderer.draw_icon(glyph, Color::WHITE, bounds, viewport);
                let pixels = renderer.screenshot(Size::new(phys_w, phys_h), scale, Color::BLACK);
                let luma = |buf: &[u8], x: usize, y: usize| -> u8 {
                    let idx = (y * phys_w as usize + x) * 4;
                    buf[idx]
                };

                // Zero-leak border: the snapped quad must stay strictly within its n×n box.
                for dx in 0..n {
                    assert_eq!(
                        luma(&pixels, x0 + dx, y0 - 1),
                        0,
                        "top leak for {glyph} at size={size}, scale={scale}"
                    );
                    assert_eq!(
                        luma(&pixels, x0 + dx, y0 + n),
                        0,
                        "bottom leak for {glyph} at size={size}, scale={scale}"
                    );
                }
                for dy in 0..n {
                    assert_eq!(
                        luma(&pixels, x0 - 1, y0 + dy),
                        0,
                        "left leak for {glyph} at size={size}, scale={scale}"
                    );
                    assert_eq!(
                        luma(&pixels, x0 + n, y0 + dy),
                        0,
                        "right leak for {glyph} at size={size}, scale={scale}"
                    );
                }

                // Fractional-origin invariance: shifting by a non-integer logical offset
                // must produce a bit-identical n×n physical patch (zero row/column drops).
                let shifted_bounds = Rectangle::new(
                    Point::new(origin.x + 0.37, origin.y + 0.63),
                    Size::new(size, size),
                );
                let shifted_snapped = snap_icon_bounds(shifted_bounds, scale);
                assert_eq!(shifted_snapped.physical_px, snapped.physical_px);
                let sx0 = (scale * shifted_snapped.bounds.x).round() as usize;
                let sy0 = (scale * shifted_snapped.bounds.y).round() as usize;

                renderer.reset(viewport);
                renderer.draw_icon(glyph, Color::WHITE, shifted_bounds, viewport);
                let shifted = renderer.screenshot(Size::new(phys_w, phys_h), scale, Color::BLACK);
                for dy in 0..n {
                    for dx in 0..n {
                        assert_eq!(
                            luma(&pixels, x0 + dx, y0 + dy),
                            luma(&shifted, sx0 + dx, sy0 + dy),
                            "fractional origin drift at ({dx},{dy}) for {glyph} size={size} scale={scale}"
                        );
                    }
                }

                // Linear-coverage symmetry: separates true 1:1 rasterization from tiny-skia's
                // 4×4 subpixel curve quantization without sRGB low-end amplification.
                let mut peak = 0_u8;
                let mut energy = 0.0_f32;
                let mut moment_x = 0.0_f32;
                let mut moment_y = 0.0_f32;
                let mut h_diff_sum = 0.0_f32;
                let mut v_diff_sum = 0.0_f32;
                let mut max_h_lin = 0.0_f32;
                let mut max_v_lin = 0.0_f32;

                for dy in 0..n {
                    for dx in 0..n {
                        let raw = luma(&pixels, x0 + dx, y0 + dy);
                        peak = peak.max(raw);
                        let c = to_linear(raw);
                        energy += c;
                        moment_x += dx as f32 * c;
                        moment_y += dy as f32 * c;

                        let ch = to_linear(luma(&pixels, x0 + (n - 1 - dx), y0 + dy));
                        let dh = (c - ch).abs();
                        h_diff_sum += dh;
                        max_h_lin = max_h_lin.max(dh);

                        if check_vertical {
                            let cv = to_linear(luma(&pixels, x0 + dx, y0 + (n - 1 - dy)));
                            let dv = (c - cv).abs();
                            v_diff_sum += dv;
                            max_v_lin = max_v_lin.max(dv);
                        }
                    }
                }

                assert!(
                    peak >= 180,
                    "icon {glyph} at size={size}, scale={scale} rendered too faint (peak={peak})"
                );
                assert!(
                    energy > 0.0,
                    "empty icon {glyph} at size={size}, scale={scale}"
                );

                let mid = (n as f32 - 1.0) * 0.5;
                let cx_err = (moment_x / energy - mid).abs();
                let h_rel = h_diff_sum / energy;
                assert!(
                    max_h_lin <= 0.28 && h_rel <= 0.12 && cx_err <= 0.15,
                    "horizontal asymmetry for {glyph} size={size} scale={scale}: max={max_h_lin:.3}, rel={h_rel:.3}, cx_err={cx_err:.3}"
                );
                if check_vertical {
                    let cy_err = (moment_y / energy - mid).abs();
                    let v_rel = v_diff_sum / energy;
                    assert!(
                        max_v_lin <= 0.28 && v_rel <= 0.12 && cy_err <= 0.15,
                        "vertical asymmetry for {glyph} size={size} scale={scale}: max={max_v_lin:.3}, rel={v_rel:.3}, cy_err={cy_err:.3}"
                    );
                }
            }
            assert!(
                !renderer.icon_cache.has_any_halo(),
                "non-glowing icons must never populate halo cache entries"
            );
        }
    }

    #[test]
    #[ignore = "requires a working Vulkan or Wayland EGL adapter"]
    fn small_ram_and_cpu_icons_preserve_interior_contrast() {
        use iced_core::{Renderer as _, renderer::Headless as _};
        let mut renderer = iced_futures::futures::executor::block_on(Renderer::new(
            Font::DEFAULT,
            Pixels(16.0),
            None,
        ))
        .expect("a render adapter is required for this pixel test");

        let viewport = Rectangle::with_size(Size::new(64.0, 64.0));
        let bounds = Rectangle::new(Point::new(9.5, 9.5), Size::new(15.0, 15.0));

        for scale in [1.0_f32, 128.0 / 120.0] {
            renderer.set_scale_factor(scale);
            let phys_w = (viewport.width * scale).ceil() as u32;
            let phys_h = (viewport.height * scale).ceil() as u32;
            let snapped = snap_icon_bounds(bounds, scale);
            let x0 = (scale * snapped.bounds.x).round() as usize;
            let y0 = (scale * snapped.bounds.y).round() as usize;
            let n = snapped.physical_px as usize;

            // CPU: center horizontal slice must keep dark separation inside the core
            // and between the outer wall and inner core.
            renderer.reset(viewport);
            renderer.draw_icon("▣", Color::WHITE, bounds, viewport);
            let cpu_pixels = renderer.screenshot(Size::new(phys_w, phys_h), scale, Color::BLACK);
            let cpu_row: Vec<u8> = (0..n)
                .map(|dx| cpu_pixels[((y0 + n / 2) * phys_w as usize + (x0 + dx)) * 4])
                .collect();
            let cpu_peak = cpu_row.iter().copied().max().unwrap_or(0);
            let center_luma = cpu_row[n / 2];
            assert!(
                cpu_peak >= 180 && center_luma < cpu_peak / 3,
                "CPU interior collapsed at scale {scale}: row={cpu_row:?}"
            );
            let dark_gaps = cpu_row
                .windows(2)
                .filter(|w| w[0] >= cpu_peak / 2 && w[1] < cpu_peak / 2)
                .count();
            assert!(
                dark_gaps >= 2,
                "CPU outer-to-inner wall gap collapsed at scale {scale}: row={cpu_row:?}"
            );

            // RAM: vertical slice through the right horizontal bars must resolve
            // distinct dark gaps separating the three bars.
            renderer.reset(viewport);
            renderer.draw_icon("▤", Color::WHITE, bounds, viewport);
            let ram_pixels = renderer.screenshot(Size::new(phys_w, phys_h), scale, Color::BLACK);
            let bar_col = x0 + (n * 14) / 24;
            let ram_col: Vec<u8> = (0..n)
                .map(|dy| ram_pixels[((y0 + dy) * phys_w as usize + bar_col) * 4])
                .collect();
            let ram_peak = ram_col.iter().copied().max().unwrap_or(0);
            let bright_bands = ram_col
                .iter()
                .enumerate()
                .filter(|&(i, &v)| v >= ram_peak / 2 && (i == 0 || ram_col[i - 1] < ram_peak / 2))
                .count();
            assert!(
                ram_peak >= 180 && bright_bands >= 3,
                "RAM horizontal bars merged at scale {scale}: col={ram_col:?}"
            );
        }
    }
}
