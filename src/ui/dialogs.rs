//! The tester's form, its report, and the indicator list.
use std::io::Write;
use std::path::Path;

use eframe::egui::{self, RichText, TextEdit};

use super::ReportBox;
use super::chart::{Chart, curve};
use super::theme::{Theme, mono, serif};
use crate::engine::{Feed, tf_name};
use crate::fmt::{commas, count, g};
use crate::indicators as ta;
use crate::strategy::Strategy;
use crate::tester::{Rules, template};

pub enum Answer<T> { Open, Cancel, Go(T) }

type Order = (Strategy, Rules, usize, f64, bool);

/// Where a window of this size opens: the middle of the screen.
fn middle(ctx: &egui::Context, w: f32, h: f32) -> egui::Pos2 { (ctx.content_rect().center() - egui::vec2(w, h) / 2.0).max(egui::Pos2::ZERO) }

pub struct TesterBox { strategy: String, rules: String, feed: usize, tf: f64, live: bool, pub problem: String, warned: String }

impl Default for TesterBox {
    fn default() -> Self { TesterBox { strategy: String::new(), rules: template(), feed: 0, tf: 0.0, live: false, problem: String::new(), warned: String::new() } }
}

impl TesterBox {
    pub fn choose(&mut self, feed: usize, feeds: &[Feed], charts: &[Chart]) {
        self.feed = feed;
        self.tf = charts.iter().find(|c| c.feed == feed).map_or(feeds[feed].native.tf, |c| c.tf);
        self.problem.clear();
    }

    /// A strategy that carries its own rules fills the box with them, so a
    /// size cannot be left at the default by forgetting to type it.
    fn picked(&mut self) {
        self.problem.clear();
        let untouched = self.rules.trim() == template().trim() || self.rules.trim().is_empty();
        if !untouched || !Path::new(self.strategy.trim()).is_file() { return }
        match Strategy::load(Path::new(self.strategy.trim())) {
            Ok(s) if !s.rules.trim().is_empty() => self.rules = s.rules.trim().to_owned(),
            Ok(_) => {}
            Err(e) => self.problem = e,
        }
    }

    fn check(&mut self) -> Result<Order, String> {
        let s = Strategy::load(Path::new(self.strategy.trim()))?;
        let (rules, odd) = Rules::parse(&self.rules)?;
        if !odd.is_empty() && self.warned != self.rules {
            self.warned = self.rules.clone();
            return Err(format!("Not rules, so they would be ignored: {}.\nPress Run again to go ahead without them.", odd.join(", ")));
        }
        Ok((s, rules, self.feed, self.tf, self.live))
    }

    pub fn ui(&mut self, ctx: &egui::Context, feeds: &[Feed], charts: &[Chart], t: &Theme) -> Answer<Order> {
        let (mut answer, mut open) = (Answer::Open, true);
        egui::Window::new("Tester").open(&mut open).collapsible(false).default_width(620.0).default_pos(middle(ctx, 620.0, 460.0)).show(ctx, |ui| {
            egui::Grid::new("tester").num_columns(2).spacing([12.0, 8.0]).show(ui, |ui| {
                ui.label("Strategy file");
                ui.horizontal(|ui| {
                    let line = ui.add(TextEdit::singleline(&mut self.strategy).desired_width(400.0).hint_text("a .py file with a signal(bars, pos) function"));
                    super::named(&line, "Strategy file");
                    if line.lost_focus() { self.picked() }
                    if ui.button("Browse...").clicked()
                        && let Some(p) = rfd::FileDialog::new().set_title("Strategy file").add_filter("Python strategy", &["py"]).add_filter("All files", &["*"]).pick_file() {
                        self.strategy = p.to_string_lossy().into_owned();
                        self.picked();
                    }
                });
                ui.end_row();
                ui.label("Market");
                let was = self.feed;
                let r = egui::ComboBox::from_id_salt("market").width(300.0).selected_text(&feeds[self.feed].name).show_ui(ui, |ui| {
                    let mut by_name: Vec<usize> = (0..feeds.len()).collect();
                    by_name.sort_by_cached_key(|i| feeds[*i].name.to_lowercase());
                    for i in by_name { ui.selectable_value(&mut self.feed, i, &feeds[i].name); }
                });
                super::named(&r.response, "Market");
                if self.feed != was { self.choose(self.feed, feeds, charts) }
                ui.end_row();
                ui.label("Timeframe");
                let f = &feeds[self.feed];
                let r = egui::ComboBox::from_id_salt("tester tf").width(120.0).selected_text(tf_name(self.tf)).show_ui(ui, |ui| {
                    for x in f.timeframes() { ui.selectable_value(&mut self.tf, x, format!("{}{}", tf_name(x), if x == f.native.tf { "  (file)" } else { "" })); }
                });
                super::named(&r.response, "Timeframe");
                ui.end_row();
                ui.label("Rules");
                ui.vertical(|ui| {
                    egui::ScrollArea::both().max_height(230.0).show(ui, |ui| {
                        super::named(&ui.add(TextEdit::multiline(&mut self.rules).font(mono(11.0)).desired_width(f32::INFINITY).desired_rows(12)), "Rules");
                    });
                    ui.horizontal(|ui| {
                        if ui.button("From a file...").clicked()
                            && let Some(p) = rfd::FileDialog::new().set_title("Rules file").add_filter("Rules", &["txt", "rules", "cfg", "ini"]).add_filter("All files", &["*"]).pick_file() {
                            match std::fs::read_to_string(&p) { Ok(s) => self.rules = s, Err(e) => self.problem = e.to_string() }
                        }
                        if ui.button("Defaults").clicked() { self.rules = template() }
                    });
                });
                ui.end_row();
                ui.label("");
                ui.checkbox(&mut self.live, "Forward test: trade live as the replay plays")
                    .on_hover_text("Off: run the whole file now and report at once.\nOn: the strategy is asked about each bar only once the replay has closed it, from where the replay is now. \
                                    Bars before that are history it can read but not trade.");
                ui.end_row();
            });
            // the money this run is about, always in sight
            let line = match Rules::parse(&self.rules) {
                Ok((r, _)) => {
                    let size = format!("{}{}", g(r.size, 8), if r.size_pct { "% of equity" } else if r.lot > 0.0 { " lots" } else { " units" });
                    let own = feeds[self.feed].bid.is_some() && feeds[self.feed].ask.is_some() && r.spread == 0.0;
                    let spread = if own { "the file's own".into() } else if r.spread > 0.0 { format!("{}{}", g(r.spread, 6), if r.spread_pct { "%" } else { "" }) } else { "NONE".to_owned() };
                    RichText::new(format!("capital {}    size {size}    spread {spread}    commission {}%", commas(r.capital, 2), g(r.commission * 100.0, 6))).color(t.dim)
                }
                Err(e) => RichText::new(e).color(t.down),
            };
            ui.label(line.font(mono(11.0)));
            ui.label(RichText::new("A signal on a bar is filled at the next bar's open.").color(t.dim).size(11.0));
            if !self.problem.is_empty() { ui.label(RichText::new(&self.problem).color(t.down)); }
            ui.add_space(4.0);
            ui.horizontal(|ui| {
                if ui.add(egui::Button::new(RichText::new("Run").color(t.on_accent)).fill(t.accent).min_size(egui::vec2(70.0, 0.0))).clicked() {
                    match self.check() { Ok(o) => answer = Answer::Go(o), Err(e) => self.problem = e }
                }
                if ui.button("Cancel").clicked() { answer = Answer::Cancel }
            });
        });
        if open { answer } else { Answer::Cancel }
    }
}

pub struct IndicatorsBox { pub feed: Option<usize>, rows: Vec<(bool, usize)> }

impl IndicatorsBox {
    pub fn new(feed: Option<usize>, now: &[(String, usize)]) -> IndicatorsBox {
        IndicatorsBox { feed, rows: ta::LIST.iter().map(|(name, _, n)| match now.iter().find(|x| x.0 == *name) { Some(x) => (true, x.1), None => (false, *n) }).collect() }
    }

    pub fn ui(&mut self, ctx: &egui::Context, feeds: &[Feed], t: &Theme) -> Answer<Vec<(String, usize)>> {
        let (mut answer, mut open) = (Answer::Open, true);
        let title = self.feed.map_or("Indicators for every chart".to_owned(), |k| format!("Indicators for {}", feeds[k].name));
        egui::Window::new(title).id(egui::Id::unique("indicators")).open(&mut open).collapsible(false).default_width(380.0).default_pos(middle(ctx, 380.0, 540.0)).show(ctx, |ui| {
            egui::ScrollArea::vertical().max_height(430.0).show(ui, |ui| {
                egui::Grid::new("inds").num_columns(3).spacing([18.0, 5.0]).show(ui, |ui| {
                    for ((name, own, _), (on, n)) in ta::LIST.iter().zip(&mut self.rows) {
                        ui.checkbox(on, *name);
                        let r = ui.add(egui::DragValue::new(n).range(1..=ta::PERIOD_MAX)).on_hover_text("Period, in bars of the chart. Drag it, or click and type.");
                        super::named(&r, &format!("{name} period"));
                        ui.label(RichText::new(if *own { "own pane" } else { "on price" }).color(t.dim));
                        ui.end_row();
                    }
                });
            });
            ui.separator();
            ui.horizontal(|ui| {
                if ui.button("OK").clicked() {
                    answer = Answer::Go(ta::LIST.iter().zip(&self.rows).filter(|r| r.1.0).map(|(l, r)| (l.0.to_owned(), r.1)).collect());
                }
                if ui.button("Cancel").clicked() { answer = Answer::Cancel }
                if ui.button("Clear all").clicked() { for r in &mut self.rows { r.0 = false } }
            });
        });
        if open { answer } else { Answer::Cancel }
    }
}

/// Draw one report.  Something to say comes back when a file was saved.
pub fn report(ctx: &egui::Context, k: usize, b: &mut ReportBox, t: &Theme) -> Option<Result<String, String>> {
    let (r, mut said) = (&b.report, None);
    if !b.open { return None }
    let mode = if r.live { "forward test" } else { "backtest" };
    egui::Window::new(format!("{mode} of {}", r.strategy)).id(egui::Id::unique(("report", k))).open(&mut b.open).default_size([1040.0, 540.0]).default_pos(middle(ctx, 1040.0, 540.0)).show(ctx, |ui| {
        let speed = if r.live { String::new() } else { format!("   run in {:.2}s ({} bars/s)", r.seconds, count((r.equity.len() as f64 / r.seconds.max(1e-9)) as usize)) };
        ui.label(RichText::new(format!("{}   {}   {} bars   {} trades{speed}", r.market, tf_name(r.bars.tf), count(r.equity.len()), count(r.trades.len()))).font(serif(14.0)));
        if !r.note.is_empty() { ui.label(RichText::new(&r.note).color(t.accent)); }
        if r.trades.is_empty() { ui.label("No trades. The strategy never asked for a position, or every signal was refused by a rule."); }
        ui.horizontal(|ui| {
            for (what, name) in [("Save trade log...", "trades"), ("Save equity curve...", "equity")] {
                if ui.button(what).clicked() {
                    let stem: String = r.market.chars().map(|c| if c.is_ascii_alphanumeric() || "_.-".contains(c) { c } else { '_' }).collect();
                    let Some(p) = rfd::FileDialog::new().set_title(what).add_filter("CSV", &["csv"]).set_file_name(format!("{stem}_{name}.csv")).save_file() else { continue };
                    let done = std::fs::File::create(&p).and_then(|f| {
                        let mut w = std::io::BufWriter::new(f);
                        if name == "trades" { r.write_trades(&mut w)? } else { r.write_equity(&mut w)? }
                        w.flush()
                    });
                    said = Some(done.map(|_| format!("saved {}", p.display())).map_err(|e| format!("Could not save {}: {e}", p.display())));
                }
            }
        });
        ui.horizontal_top(|ui| {
            egui::ScrollArea::vertical().max_width(430.0).id_salt("numbers").show(ui, |ui| {
                egui::Grid::new(("numbers", k)).num_columns(2).spacing([16.0, 3.0]).show(ui, |ui| {
                    for (name, text) in &b.rows {
                        ui.label(RichText::new(*name).color(t.dim));
                        ui.label(RichText::new(text).font(mono(11.0)));
                        ui.end_row();
                    }
                });
            });
            curve(ui, r, t);
        });
    });
    said
}
