//! Warm neutrals, a clay accent, no cold blues.  Change a hex here and the
//! whole window follows.
use eframe::egui::{self, Color32, CornerRadius, FontData, FontDefinitions, FontFamily, FontId, Shadow, Stroke};

#[derive(Clone, Copy)]
pub struct Theme {
    pub canvas: Color32, pub bg: Color32, pub panel: Color32, pub plot: Color32, pub fg: Color32, pub dim: Color32,
    pub grid: Color32, pub line: Color32, pub accent: Color32, pub accent_hi: Color32, pub on_accent: Color32,
    pub up: Color32, pub down: Color32, pub last: Color32, pub mark: Color32, pub curves: [Color32; 6],
}

const fn hex(v: u32) -> Color32 { Color32::from_rgb((v >> 16) as u8, (v >> 8) as u8, v as u8) }

pub const DARK: Theme = Theme {
    canvas: hex(0x121211), bg: hex(0x1F1E1D), panel: hex(0x272625), plot: hex(0x1C1B1A), fg: hex(0xF2F0E9), dim: hex(0x938F86),
    grid: hex(0x2E2C29), line: hex(0x3B3834), accent: hex(0xD97757), accent_hi: hex(0xE68E6F), on_accent: hex(0x1A1917),
    up: hex(0x5FA98A), down: hex(0xE0785C), last: hex(0x8E8A82), mark: hex(0xCFCBC1),
    curves: [hex(0xD97757), hex(0x5FA98A), hex(0xD9A441), hex(0xB98BA5), hex(0xC7B393), hex(0x7FA3B0)],
};
pub const LIGHT: Theme = Theme {
    canvas: hex(0xE6E3D8), bg: hex(0xFAF9F5), panel: hex(0xF2F0E8), plot: hex(0xFDFCF9), fg: hex(0x23221F), dim: hex(0x84817A),
    grid: hex(0xE8E4D9), line: hex(0xDCD7C9), accent: hex(0xC96442), accent_hi: hex(0xB0523A), on_accent: hex(0xFDFCF9),
    up: hex(0x1F7A5C), down: hex(0xC2593A), last: hex(0x8C8880), mark: hex(0x3C3A36),
    curves: [hex(0xC96442), hex(0x1F7A5C), hex(0xB07A14), hex(0x8E5F7E), hex(0x9A8259), hex(0x4D7A88)],
};

pub fn mono(size: f32) -> FontId { FontId::monospace(size) }
pub fn serif(size: f32) -> FontId { FontId::new(size, FontFamily::Name("serif".into())) }

pub fn apply(ctx: &egui::Context, t: &Theme, dark: bool) {
    // Windows' own faces, where they are; what egui carries, where not
    let mut fonts = FontDefinitions::default();
    let dir = std::env::var("WINDIR").unwrap_or_default();
    let mut add = |family: FontFamily, files: &[&str]| {
        let list = fonts.families.entry(family).or_default();
        for f in files {
            if let Ok(b) = std::fs::read(format!("{dir}\\Fonts\\{f}")) {
                fonts.font_data.insert((*f).into(), FontData::from_owned(b).into());
                list.insert(0, (*f).into());
                break;
            }
        }
    };
    add(FontFamily::Proportional, &["segoeui.ttf"]);
    add(FontFamily::Monospace, &["CascadiaMono.ttf", "consola.ttf"]);
    let serif = FontFamily::Name("serif".into());
    add(serif.clone(), &["georgia.ttf"]);
    let rest = fonts.families[&FontFamily::Proportional].clone();
    fonts.families.get_mut(&serif).unwrap().extend(rest);
    ctx.set_fonts(fonts);

    ctx.set_theme(if dark { egui::Theme::Dark } else { egui::Theme::Light });
    ctx.all_styles_mut(|s| {
        let v = &mut s.visuals;
        *v = if dark { egui::Visuals::dark() } else { egui::Visuals::light() };
        v.panel_fill = t.panel;
        v.window_fill = t.bg;
        v.window_stroke = Stroke::new(1.0, t.line);
        v.window_shadow = Shadow::NONE;
        v.window_corner_radius = CornerRadius::same(4);
        v.extreme_bg_color = t.plot;
        v.faint_bg_color = t.panel;
        v.selection.bg_fill = t.accent;
        v.selection.stroke = Stroke::new(1.0, t.on_accent);
        v.hyperlink_color = t.accent;
        v.slider_trailing_fill = true;
        for (w, bg, edge, fg) in [
            (&mut v.widgets.noninteractive, t.bg, t.line, t.fg), (&mut v.widgets.inactive, t.bg, t.line, t.fg),
            (&mut v.widgets.hovered, t.grid, t.dim, t.fg), (&mut v.widgets.active, t.line, t.accent, t.fg), (&mut v.widgets.open, t.grid, t.line, t.fg),
        ] {
            w.bg_fill = bg;
            w.weak_bg_fill = bg;
            w.bg_stroke = Stroke::new(1.0, edge);
            w.fg_stroke = Stroke::new(1.0, fg);
            w.corner_radius = CornerRadius::same(5);
            w.expansion = 0.0;
        }
        v.widgets.inactive.bg_fill = t.line;           // the slider's groove
        s.spacing.button_padding = egui::vec2(9.0, 4.0);
        s.spacing.item_spacing = egui::vec2(6.0, 5.0);
    });
}
