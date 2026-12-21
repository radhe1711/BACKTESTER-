// No console window beside the program on Windows.
#![cfg_attr(windows, windows_subsystem = "windows")]
use market_replay::ui::{App, VERSION};

fn main() -> eframe::Result {
    let mut files = vec![];
    let mut dark = true;
    for a in std::env::args_os().skip(1) {
        if a == "--light" { dark = false } else { files.push(a.into()) }
    }
    let icon = eframe::icon_data::from_png_bytes(include_bytes!("../assets/icon.png")).expect("the icon is a good PNG");
    let options = eframe::NativeOptions {
        viewport: eframe::egui::ViewportBuilder::default().with_inner_size([1480.0, 900.0]).with_min_inner_size([720.0, 420.0]).with_icon(icon).with_app_id("MarketReplay"),
        renderer: eframe::Renderer::Wgpu,
        ..Default::default()
    };
    eframe::run_native(&format!("Market Replay {VERSION}"), options, Box::new(move |cc| Ok(Box::new(App::new(cc, files, dark)))))
}
