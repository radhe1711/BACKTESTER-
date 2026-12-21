//! The window: toolbar, watch list, charts, the wall, and the tester.
pub mod chart;
pub mod theme;
mod dialogs;

use std::collections::VecDeque;
use std::path::{Path, PathBuf};
use std::sync::atomic::{AtomicBool, AtomicU64, AtomicUsize, Ordering::Relaxed};
use std::sync::mpsc::{Receiver, Sender, channel};
use std::sync::{Arc, Mutex};
use std::time::{Duration, Instant};

use eframe::egui::{self, Align2, Color32, Key, Modifiers, Panel, Pos2, Rect, RichText, Sense, Shape, Stroke, Ui, pos2, vec2};
use serde_json::{Value, json};

use crate::engine::{Bars, Clock, Feed, TICK, tf_name};
use crate::fmt::{commas, count, digits_for, g, time};
use crate::indicators as ta;
use crate::loader::{Res, abspath, cache_dir};
use crate::strategy::Strategy;
use crate::tester::{Report, Rules, Run, Series};
use chart::{Chart, Marks};
use dialogs::{IndicatorsBox, TesterBox};
use theme::{DARK, LIGHT, Theme, mono};

pub const VERSION: &str = env!("CARGO_PKG_VERSION");
/// More files than this open as the wall: too many to chart at once.
const AUTO_CHART: usize = 8;
const DATA: &[&str] = &["csv", "txt", "tsv", "parquet", "pq", "feather", "arrow", "json", "jsonl", "ndjson", "xlsx", "xls", "xlsm", "ods",
    "gz", "zst", "bz2", "lz4"];
/// What a slow strategy may take of one frame before the replay waits for it.
const TEST_SLICE: Duration = Duration::from_millis(8);
/// Frames a chart is held to its tile.  A window is kept on screen by the size
/// it had the frame before, so one frame would put a shrinking one off its spot.
const SETTLE: u8 = 3;
const SPEED_MAX: f64 = 1e6;

struct Job { path: PathBuf, rows: AtomicU64 }

/// Files being opened on worker threads.
struct Loader { queue: Arc<Mutex<VecDeque<Arc<Job>>>>, busy: Arc<Mutex<Vec<Arc<Job>>>>, send: Sender<(PathBuf, Res<Feed>)>, done: Receiver<(PathBuf, Res<Feed>)>,
    waiting: Vec<PathBuf>, threads: Arc<AtomicUsize> }

impl Loader {
    fn new() -> Loader {
        let (send, done) = channel();
        Loader { queue: Default::default(), busy: Default::default(), send, done, waiting: vec![], threads: Default::default() }
    }

    fn add(&mut self, mut paths: Vec<PathBuf>, ctx: &egui::Context) {
        // files that are ready to map first, then the quick ones: the markets
        // that can be on screen now should not wait for a big conversion
        paths.sort_by_cached_key(|p| (!cache_dir(p).is_ok_and(|d| d.join("meta.json").exists()), std::fs::metadata(p).map_or(0, |m| m.len())));
        self.waiting.extend(paths.iter().cloned());
        self.queue.lock().unwrap().extend(paths.into_iter().map(|path| Arc::new(Job { path, rows: AtomicU64::new(0) })));
        let want = std::thread::available_parallelism().map_or(4, |n| n.get()).min(16).min(self.waiting.len());
        while self.threads.load(Relaxed) < want {
            self.threads.fetch_add(1, Relaxed);
            let (queue, busy, send, threads, ctx) = (self.queue.clone(), self.busy.clone(), self.send.clone(), self.threads.clone(), ctx.clone());
            std::thread::spawn(move || {
                loop {
                    let Some(job) = queue.lock().unwrap().pop_front() else { break };
                    busy.lock().unwrap().push(job.clone());
                    let said = |n| { job.rows.store(n, Relaxed); ctx.request_repaint_after(Duration::from_millis(200)); };
                    // a file that trips the program up must not take the queue with it
                    let got = std::panic::catch_unwind(std::panic::AssertUnwindSafe(|| Feed::open(&job.path, &said)))
                        .unwrap_or_else(|_| Err("the file could not be read".into()));
                    busy.lock().unwrap().retain(|j| !Arc::ptr_eq(j, &job));
                    let _ = send.send((job.path.clone(), got));
                    ctx.request_repaint();
                }
                threads.fetch_sub(1, Relaxed);
            });
        }
    }
}

/// A backtest on its own thread.
struct Testing { done: Receiver<Res<Report>>, at: Arc<AtomicUsize>, total: usize, stop: Arc<AtomicBool>, feed: usize }

/// A strategy trading along with the replay.
struct Live { run: Run, strategy: Strategy, feed: usize, bars: Arc<Bars>, shown: (usize, i32, usize) }

struct ReportBox { report: Report, rows: Vec<(&'static str, String)>, open: bool }

pub struct App {
    theme: Theme,
    feeds: Vec<Feed>, clock: Clock, charts: Vec<Chart>, indicators: Vec<(String, usize)>,
    playing: bool, last_frame: Instant, rate: f64,
    loader: Loader, auto_chart: bool, restore: Option<Value>,
    wall: bool, watch: bool, central: Rect,
    testing: Option<Testing>, live: Option<Live>, reports: Vec<ReportBox>,
    tester: Option<TesterBox>, ind_box: Option<IndicatorsBox>, tester_memory: Option<TesterBox>,
    errors: Vec<String>, note: (String, Instant),
    picked: usize,
    /// The feeds by name: they arrive in whatever order they were ready.
    order: Vec<usize>,
}

fn norm(p: &Path) -> PathBuf { abspath(p) }

/// What a screen reader calls a control that has no text beside it.
fn named(r: &egui::Response, name: &str) { r.ctx.accesskit_node_builder(r.id, |n| n.set_label(name)); }

impl App {
    pub fn new(cc: &eframe::CreationContext<'_>, files: Vec<PathBuf>, dark: bool) -> App {
        let theme = if dark { DARK } else { LIGHT };
        theme::apply(&cc.egui_ctx, &theme, dark);
        let mut a = App {
            theme, feeds: vec![], clock: Clock::default(), charts: vec![], indicators: vec![], playing: false, last_frame: Instant::now(), rate: 0.0,
            loader: Loader::new(), auto_chart: false, restore: None, wall: false, watch: true, central: Rect::NOTHING,
            testing: None, live: None, reports: vec![], tester: None, ind_box: None, tester_memory: None,
            errors: vec![], note: (String::new(), Instant::now()), picked: 0, order: vec![],
        };
        a.load(files, &cc.egui_ctx);
        a
    }

    fn say(&mut self, s: impl Into<String>) { self.note = (s.into(), Instant::now() + Duration::from_secs(5)); }
    fn loading(&self) -> bool { !self.loader.waiting.is_empty() }

    // -- files ---------------------------------------------------------------

    fn load(&mut self, paths: Vec<PathBuf>, ctx: &egui::Context) {
        let mut have: Vec<PathBuf> = self.feeds.iter().map(|f| norm(&f.path)).chain(self.loader.waiting.iter().map(|p| norm(p))).collect();
        let new: Vec<PathBuf> = paths.into_iter().filter(|p| { let n = norm(p); let fresh = !have.contains(&n); have.push(n); fresh }).collect();
        if new.is_empty() { return }
        self.auto_chart = new.len() <= AUTO_CHART && self.charts.len() < AUTO_CHART;
        self.loader.add(new, ctx);
    }

    fn pick_files(&mut self, ctx: &egui::Context) {
        let mut d = rfd::FileDialog::new().set_title("Open market data").add_filter("Market data", DATA).add_filter("All files", &["*"]);
        if let Some(dir) = self.feeds.last().and_then(|f| f.path.parent()) { d = d.set_directory(dir) }
        if let Some(p) = d.pick_files() { self.load(p, ctx) }
    }

    fn drain(&mut self) {
        let mut any = false;
        while let Ok((path, got)) = self.loader.done.try_recv() {
            any = true;
            self.loader.waiting.retain(|p| *p != path);
            match got {
                Ok(mut f) => {
                    self.clock.join(&mut f);
                    self.feeds.push(f);
                    if self.auto_chart && self.restore.is_none() { self.open_chart(self.feeds.len() - 1); self.tile() }
                }
                Err(e) => self.errors.push(format!("{}: {e}", path.file_name().unwrap_or_default().to_string_lossy())),
            }
        }
        if any {
            self.order = (0..self.feeds.len()).collect();
            self.order.sort_by_cached_key(|i| self.feeds[*i].name.to_lowercase());
        }
        if any && !self.loading() {
            if self.restore.is_some() { self.finish_workspace() }
            else if self.charts.is_empty() && !self.feeds.is_empty() { self.wall = true }
        }
    }

    fn clear(&mut self) {
        self.stop_live(false);
        if let Some(t) = self.testing.take() { t.stop.store(true, Relaxed) }
        self.charts.clear();
        self.feeds.clear();
        self.order.clear();
        self.clock.restart(&mut []);
        self.playing = false;
        self.picked = 0;
    }

    // -- workspaces ----------------------------------------------------------

    fn save_workspace(&mut self) {
        if self.feeds.is_empty() { return self.say("open some data first") }
        let Some(mut p) = rfd::FileDialog::new().set_title("Save workspace").add_filter("Workspace", &["mrw"]).set_file_name("workspace.mrw").save_file() else { return };
        if p.extension().is_none() { p.set_extension("mrw"); }
        match std::fs::write(&p, serde_json::to_string_pretty(&self.workspace()).unwrap()) {
            Ok(()) => self.say(format!("workspace saved: {} files, {} charts", self.feeds.len(), self.charts.len())),
            Err(e) => self.errors.push(format!("Could not save the workspace: {e}")),
        }
    }

    pub fn workspace(&self) -> Value {
        let charts: Vec<Value> = self.charts.iter().map(|c| json!({
            "path": self.feeds[c.feed].path, "tf": if c.tf == TICK { c.candle } else { c.tf }, "view": if c.tf == TICK { "Quotes" } else { "Candles" }, "follow": c.follow, "indicators": c.inds,
        })).collect();
        json!({ "version": 1, "files": self.feeds.iter().map(|f| &f.path).collect::<Vec<_>>(), "indicators": self.indicators,
                "speed": 1 + (self.clock.speed.log10() / 6.0 * 99.0).round() as i64, "multiple": self.clock.speed,
                "mode": if self.clock.synced { "Synced" } else { "Independent" }, "wall": self.wall, "charts": charts })
    }

    fn open_workspace(&mut self, ctx: &egui::Context) {
        let Some(p) = rfd::FileDialog::new().set_title("Open workspace").add_filter("Workspace", &["mrw"]).add_filter("All files", &["*"]).pick_file() else { return };
        let got = std::fs::read(&p).map_err(|e| e.to_string()).and_then(|b| serde_json::from_slice(&b).map_err(|e| e.to_string()));
        match got.and_then(|w| self.restore_workspace(w, ctx)) {
            Ok(()) => {}
            Err(e) => self.errors.push(format!("Could not open the workspace: {e}")),
        }
    }

    /// Everything that can refuse the file comes before anything is closed.
    pub fn restore_workspace(&mut self, w: Value, ctx: &egui::Context) -> Res<()> {
        let files: Vec<PathBuf> = w["files"].as_array().ok_or("this is not a workspace file")?.iter().filter_map(|f| Some(f.as_str()?.into())).collect();
        let (here, gone): (Vec<_>, Vec<_>) = files.into_iter().partition(|p| p.exists());
        if here.is_empty() { return Err("none of its files are still there".into()) }
        for p in gone { self.errors.push(format!("no longer there: {}", p.display())) }
        self.charts.clear();
        self.indicators = indicator_list(&w["indicators"]);
        self.clock.speed = w["multiple"].as_f64().unwrap_or_else(|| 10f64.powf((w["speed"].as_f64().unwrap_or(1.0) - 1.0) / 99.0 * 6.0)).clamp(1.0, SPEED_MAX);
        self.set_synced(w["mode"] == "Synced");
        self.restore = Some(w);
        self.load(here, ctx);
        if !self.loading() { self.finish_workspace() }
        Ok(())
    }

    fn finish_workspace(&mut self) {
        let Some(w) = self.restore.take() else { return };
        for c in w["charts"].as_array().into_iter().flatten() {
            let path = norm(Path::new(c["path"].as_str().unwrap_or("")));
            let Some(k) = self.feeds.iter().position(|f| norm(&f.path) == path) else { continue };
            let i = self.open_chart(k);
            let (f, ch) = (&self.feeds[k], &mut self.charts[i]);
            let size = c["tf"].as_f64().filter(|x| *x > 0.0 && f.timeframes().contains(x));
            if let Some(x) = size { ch.candle = x }
            let tf = if c["view"] == "Quotes" { TICK } else { size.unwrap_or(f.native.tf) };
            if f.timeframes().contains(&tf) { ch.set_tf(f, tf, &egui::Context::default()) }
            if c["follow"] == false { ch.set_follow(false, f) }
            let own = indicator_list(&c["indicators"]);
            if !own.is_empty() { ch.set_indicators(own) }
        }
        self.wall = w["wall"] == true || self.charts.is_empty();
        self.tile();
        self.say(format!("workspace restored: {} files, {} charts", self.feeds.len(), self.charts.len()));
    }

    // -- charts --------------------------------------------------------------

    fn open_chart(&mut self, feed: usize) -> usize {
        if let Some(i) = self.charts.iter().position(|c| c.feed == feed) { return i }
        let mut c = Chart::new(feed, &self.feeds[feed]);
        c.set_indicators(self.indicators.clone());
        let k = (self.charts.len() % 8) as f32;
        c.place = Some(Rect::from_min_size(self.central.min + vec2(24.0, 24.0) * k, vec2(760.0, 420.0))).map(|r| (r, SETTLE));
        self.charts.push(c);
        self.charts.len() - 1
    }

    fn show_chart(&mut self, feed: usize, ctx: &egui::Context) {
        self.wall = false;
        let i = self.open_chart(feed);
        ctx.move_to_top(egui::LayerId::new(egui::Order::Middle, self.chart_id(i)));
        if self.charts.len() == 1 { self.tile() }
    }

    fn chart_id(&self, i: usize) -> egui::Id { egui::Id::unique(("chart", &self.feeds[self.charts[i].feed].path)) }

    fn tile(&mut self) {
        let (n, r) = (self.charts.len(), self.central);
        if n == 0 || !r.is_positive() { return }
        let cols = ((n as f32 * r.width() / r.height() / 1.6).sqrt().round() as usize).clamp(1, n);
        let rows = n.div_ceil(cols);
        let h = r.height() / rows as f32;
        for (i, c) in self.charts.iter_mut().enumerate() {
            let in_row = if i / cols == rows - 1 { n - cols * (rows - 1) } else { cols };
            let w = r.width() / in_row as f32;
            c.place = Some(Rect::from_min_size(r.min + vec2((i % cols) as f32 * w, (i / cols) as f32 * h), vec2(w, h))).map(|r| (r, SETTLE));
        }
    }

    fn cascade(&mut self) {
        for (i, c) in self.charts.iter_mut().enumerate() {
            c.place = Some(Rect::from_min_size(self.central.min + vec2(26.0, 26.0) * (i % 12) as f32, vec2(760.0, 420.0).min(self.central.size()))).map(|r| (r, SETTLE));
        }
    }

    // -- the replay ----------------------------------------------------------

    fn done(&self) -> bool { !self.feeds.is_empty() && self.feeds.iter().all(Feed::done) }

    fn toggle(&mut self, ctx: &egui::Context) {
        if self.feeds.is_empty() { return self.pick_files(ctx) }
        if self.done() { self.restart() }
        self.playing = !self.playing;
        self.last_frame = Instant::now();
    }

    fn step(&mut self) {
        self.playing = false;
        self.clock.step(&mut self.feeds);
        self.tick_live(true);
    }

    fn restart(&mut self) {
        self.clock.restart(&mut self.feeds);
        self.tick_live(true);
    }

    fn set_synced(&mut self, on: bool) {
        if on != self.clock.synced { self.clock.synced = on; self.restart() }
    }

    /// One frame of replay.  No limit on how far it may jump: the clock is
    /// the real one, so a frame that came late has more to show.
    fn frame(&mut self, ctx: &egui::Context) {
        let real = self.last_frame.elapsed().as_secs_f64();
        self.last_frame = Instant::now();
        if !self.playing { return }
        ctx.request_repaint();
        // a strategy slower than the replay is waited for, not skipped
        if !self.tick_live(false) { return }
        let n = self.clock.tick(&mut self.feeds, real);
        self.rate = 0.9 * self.rate + 0.1 * n as f64 / real.max(1e-6);
        self.tick_live(false);
        if self.done() { self.playing = false }
    }

    // -- the tester ----------------------------------------------------------

    fn start_test(&mut self, feed: usize, tf: f64, strategy: Strategy, rules: Rules, live: bool, ctx: &egui::Context) -> Res<()> {
        self.stop_live(false);
        for c in self.charts.iter_mut().filter(|c| c.feed == feed) { c.set_tf(&self.feeds[feed], tf, ctx); c.marks = None }
        let f = &self.feeds[feed];
        if live {
            let bars = f.bars(tf);
            let signal = strategy.on(&bars)?;
            // It starts at the bar the replay is on.  What came before is
            // history it can read, as when one is switched on in an account.
            let from = f.closed(&bars);
            let run = Run::new(Series::of(f, bars.clone()), signal, rules, from);
            self.live = Some(Live { run, strategy, feed, bars, shown: (usize::MAX, 0, 0) });
            self.tick_live(false);
            self.say(format!("forward test on {}: press Play, the strategy trades each bar as it closes", self.feeds[feed].name));
            return Ok(());
        }
        let (at, stop) = (Arc::new(AtomicUsize::new(0)), Arc::new(AtomicBool::new(false)));
        let (send, done) = channel();
        let make = f.maker(tf);
        // the rest of the feed is read on the worker too: its spread and ticks
        // walk the whole file
        let mut own = Feed::open(&f.path, &|_| {})?;
        own.reset();
        let (name, seen, halt, ctx) = (f.name.clone(), at.clone(), stop.clone(), ctx.clone());
        self.testing = Some(Testing { done, at, total: f.rows(), stop, feed });
        std::thread::spawn(move || {
            let got = (|| {
                let bars = make();
                let t = Instant::now();
                let mut run = Run::new(Series::of(&own, bars.clone()), strategy.on(&bars)?, rules, 0);
                run.drain(|i| {
                    if i & 0x3ff == 0 { seen.store(i, Relaxed); }
                    if i & 0xffff == 0 { ctx.request_repaint() }
                    !halt.load(Relaxed)
                });
                let mut r = run.result();
                (r.seconds, r.market, r.strategy) = (t.elapsed().as_secs_f64(), name, strategy.file());
                Ok(r)
            })();
            let _ = send.send(got);
            ctx.request_repaint();
        });
        Ok(())
    }

    fn drain_test(&mut self) {
        let Some(t) = &self.testing else { return };
        let got = match t.done.try_recv() {
            Ok(r) => r,
            Err(std::sync::mpsc::TryRecvError::Empty) => return,
            Err(_) => Err("the run ended without an answer".into()),
        };
        let feed = t.feed;
        self.testing = None;
        match got {
            Err(e) => self.errors.push(e),
            Ok(r) => {
                self.mark(feed, Marks { tf: r.bars.tf, trades: Arc::new(r.trades.clone()), open: None });
                self.show_report(r);
            }
        }
    }

    fn mark(&mut self, feed: usize, m: Marks) {
        for c in self.charts.iter_mut().filter(|c| c.feed == feed) { c.marks = Some(m.clone()) }
    }

    fn show_report(&mut self, report: Report) { self.reports.push(ReportBox { rows: report.rows(), report, open: true }) }

    /// Trade whatever the replay has reached.  False if there is more to do
    /// than one frame should take.
    fn tick_live(&mut self, all: bool) -> bool {
        let Some(l) = &mut self.live else { return true };
        let f = &self.feeds[l.feed];
        let (reached, closed) = (f.reached(&l.bars), f.closed(&l.bars));
        if l.run.equity.len() > 1 && closed < l.run.equity.len() {
            // The replay was rewound.  Start over with the file run afresh, so
            // whatever the strategy kept in globals starts over too.
            match l.strategy.again().and_then(|s| Ok((s.on(&l.bars)?, s))) {
                Ok((signal, s)) => { l.run = Run::new(Series::of(f, l.bars.clone()), signal, l.run.rules.clone(), 0); l.strategy = s; }
                Err(e) => { self.live = None; self.errors.push(e); return true }
            }
        }
        let until = Instant::now() + TEST_SLICE;
        let kept_up = l.run.advance(reached, closed, |_| all || Instant::now() < until);
        let now = (l.run.trades.len(), l.run.pos.side, l.run.pos.i);
        if now != l.shown {
            l.shown = now;
            let m = Marks { tf: l.bars.tf, trades: Arc::new(l.run.trades.clone()), open: (now.1 != 0).then_some(l.run.pos) };
            let feed = l.feed;
            self.mark(feed, m);
        }
        if self.live.as_ref().is_some_and(|l| l.run.finished) { self.stop_live(true) }
        kept_up
    }

    /// End a forward test.  Its marks stay on the chart.
    fn stop_live(&mut self, report: bool) {
        let Some(l) = self.live.take() else { return };
        if !report { return }
        let mut r = l.run.result();
        (r.market, r.strategy, r.live) = (self.feeds[l.feed].name.clone(), l.strategy.file(), true);
        self.show_report(r);
    }

    // -- drawing -------------------------------------------------------------

    fn toolbar(&mut self, ui: &mut Ui) {
        let t = self.theme;
        let ctx = ui.ctx().clone();
        ui.horizontal_wrapped(|ui| {
            if ui.button("Open Data...").on_hover_text("Add data files, also while running (Ctrl+O). Or drop them on the window.").clicked() { self.pick_files(&ctx) }
            ui.menu_button("Workspace", |ui| {
                if ui.button("Open...   Ctrl+Shift+O").clicked() { self.open_workspace(&ctx) }
                if ui.button("Save...   Ctrl+S").clicked() { self.save_workspace() }
            });
            if ui.button("Tester...").on_hover_text("Run a strategy file on one market (Ctrl+T)").clicked() { self.open_tester() }
            if self.live.is_some() && ui.button("Stop Test").on_hover_text("End the forward test and report on it").clicked() { self.stop_live(true) }
            ui.separator();
            let play = egui::Button::new(RichText::new(if self.playing { "Pause" } else { "Play" }).color(t.on_accent)).fill(t.accent).min_size(vec2(58.0, 0.0));
            if ui.add(play).on_hover_text("Space").clicked() { self.toggle(&ctx) }
            if ui.button("Step").on_hover_text("One more tick or bar (S)").clicked() { self.step() }
            if ui.button("Restart").on_hover_text("Rewind every market (R)").clicked() { self.restart() }
            ui.separator();
            ui.label(RichText::new("Speed").color(t.dim));
            ui.spacing_mut().slider_width = 150.0;
            named(&ui.add(egui::Slider::new(&mut self.clock.speed, 1.0..=SPEED_MAX).logarithmic(true).show_value(false)), "Speed");
            let s = self.clock.speed;
            ui.add_sized([72.0, 18.0], egui::Label::new(RichText::new(if s >= 10.0 { commas(s, 0) + "x" } else { g(s, 2) + "x" }).font(mono(11.5))));
            for (name, x, tip) in [("1x", 1.0, "real time: a 5m candle takes 5 minutes"), ("1 min/s", 60.0, "a minute of market a second"),
                                   ("1 hr/s", 3600.0, "an hour of market a second"), ("1 day/s", 86400.0, "a day of market a second")] {
                if ui.selectable_label(s == x, name).on_hover_text(tip).clicked() { self.clock.speed = x }
            }
            ui.separator();
            let mut synced = self.clock.synced;
            let r = egui::ComboBox::from_id_salt("clock").width(96.0).selected_text(if synced { "Synced" } else { "Independent" }).show_ui(ui, |ui| {
                ui.selectable_value(&mut synced, false, "Independent").on_hover_text("Every market plays from its own start");
                ui.selectable_value(&mut synced, true, "Synced").on_hover_text("One instant for all markets. Restarts the replay.");
            });
            named(&r.response, "Clock");
            self.set_synced(synced);
            ui.separator();
            if ui.button("Indicators").on_hover_text("For every chart, and ones opened later (Ctrl+I)").clicked() { self.ind_box = Some(IndicatorsBox::new(None, &self.indicators)) }
            if ui.selectable_label(self.wall, "Wall").on_hover_text("Every market as one line (Ctrl+G)").clicked() { self.wall = !self.wall }
            ui.menu_button("Charts", |ui| {
                if ui.button("Tile").clicked() { self.wall = false; self.tile() }
                if ui.button("Cascade").clicked() { self.wall = false; self.cascade() }
                if ui.button("Chart every market").clicked() {
                    for k in 0..self.feeds.len() { self.open_chart(k); }
                    self.wall = false;
                    self.tile();
                }
                if ui.button("Close charts").clicked() { self.charts.clear() }
                ui.separator();
                if ui.button("Close every market").clicked() { self.clear() }
            });
            if ui.selectable_label(self.watch, "Watch").on_hover_text("The list of markets (Ctrl+W)").clicked() { self.watch = !self.watch }
        });
    }

    fn keys(&mut self, ctx: &egui::Context) {
        let drop: Vec<PathBuf> = ctx.input(|i| i.raw.dropped_files.iter().map(|f| f.path().to_owned()).collect());
        self.load(drop, ctx);
        if ctx.egui_wants_keyboard_input() { return }
        let hit = |m, k| ctx.input_mut(|i| i.consume_key(m, k));
        if hit(Modifiers::COMMAND | Modifiers::SHIFT, Key::O) { self.open_workspace(ctx) }
        if hit(Modifiers::COMMAND, Key::O) { self.pick_files(ctx) }
        if hit(Modifiers::COMMAND, Key::S) { self.save_workspace() }
        if hit(Modifiers::COMMAND, Key::T) { self.open_tester() }
        if hit(Modifiers::COMMAND, Key::I) { self.ind_box = Some(IndicatorsBox::new(None, &self.indicators)) }
        if hit(Modifiers::COMMAND, Key::G) { self.wall = !self.wall }
        if hit(Modifiers::COMMAND, Key::W) { self.watch = !self.watch }
        if hit(Modifiers::NONE, Key::Space) { self.toggle(ctx) }
        if hit(Modifiers::NONE, Key::S) { self.step() }
        if hit(Modifiers::NONE, Key::R) { self.restart() }
    }

    fn status(&self, ui: &mut Ui) {
        let t = &self.theme;
        let (left, right) = if let Some(x) = &self.testing {
            (format!("TESTING   {} bars done, of a file of {} rows", count(x.at.load(Relaxed)), count(x.total)), String::new())
        } else if self.loading() {
            let mut busy: Vec<(u64, String)> = self.loader.busy.lock().unwrap().iter()
                .map(|j| (j.rows.load(Relaxed), j.path.file_name().unwrap_or_default().to_string_lossy().into_owned())).filter(|j| j.0 > 0).collect();
            busy.sort_by_key(|b| std::cmp::Reverse(b.0));
            let n = self.feeds.len();
            (format!("LOADING   {n} of {} markets ready", n + self.loader.waiting.len()),
             busy.iter().take(2).map(|(r, p)| format!("converting {p}  {} rows", count(*r as usize))).collect::<Vec<_>>().join("   "))
        } else if self.feeds.is_empty() {
            ("no data loaded  -  Ctrl+O, or drop a file here".into(), String::new())
        } else {
            let state = if self.done() { "DONE" } else if self.playing { "PLAYING" } else { "PAUSED" };
            let live = self.live.as_ref().map_or(String::new(), |l| {
                let (eq, cap, p) = (l.run.equity_at(self.feeds[l.feed].price_or(l.run.pos.entry)), l.run.rules.capital, l.run.pos);
                let side = ["SHORT", "FLAT", "LONG"][(p.side + 1) as usize];
                let at = if p.side != 0 { format!(" {} @ {}", g(p.qty, 6), g(p.entry, 6)) } else { String::new() };
                format!("   |   TEST {}  {side}{at}   equity {} ({:+.2}%)   {} trades", self.feeds[l.feed].name, commas(eq, 2), 100.0 * (eq - cap) / cap, count(l.run.trades.len()))
            });
            (format!("{state:>7}   {}{live}", self.clock.t.map_or("--".into(), |x| time(x, "%Y-%m-%d %H:%M:%S%.3f"))),
             format!("{} markets / {} charts   {} rows   {} rows/s", self.feeds.len(), self.charts.len(), count(self.clock.events as usize),
                     count(if self.playing { self.rate as usize } else { 0 })))
        };
        ui.horizontal(|ui| {
            ui.with_layout(egui::Layout::right_to_left(egui::Align::Center), |ui| {
                ui.label(RichText::new(right).font(mono(11.0)).color(t.dim));
                ui.with_layout(egui::Layout::left_to_right(egui::Align::Center), |ui| {
                    ui.label(RichText::new(left).font(mono(11.0)).color(t.fg));
                    if self.note.1 > Instant::now() { ui.add(egui::Label::new(RichText::new(&self.note.0).font(mono(11.0)).color(t.accent)).truncate()); }
                });
            });
        });
    }

    fn watch_list(&mut self, ui: &mut Ui) {
        let t = self.theme;
        const COLS: [(&str, f32); 6] = [("Symbol", 0.0), ("TF", 104.0), ("Last", 226.0), ("Chg %", 288.0), ("Bid", 372.0), ("Ask", 456.0)];
        let row = 19.0;
        let cell = |ui: &Ui, r: Rect, k: usize, text: &str, c: Color32| {
            let left = k < 2;
            let end = COLS[k].1 + if left { [100.0, 40.0][k] } else { 0.0 };
            if !left && end > r.width() + 4.0 { return }
            let clip = if left { Rect::from_min_max(pos2(r.left() + COLS[k].1, r.top()), pos2(r.left() + end, r.bottom())) } else { r };
            let (p, a) = if left { (r.left() + COLS[k].1 + 4.0, Align2::LEFT_CENTER) } else { (r.left() + end, Align2::RIGHT_CENTER) };
            ui.painter().with_clip_rect(clip.intersect(ui.clip_rect())).text(pos2(p, r.center().y), a, text, mono(11.0), c);
        };
        let (head, _) = ui.allocate_exact_size(vec2(ui.available_width(), row), Sense::hover());
        for (k, c) in COLS.iter().enumerate() { cell(ui, head, k, c.0, t.dim) }
        ui.painter().hline(head.x_range(), head.bottom(), Stroke::new(1.0, t.line));
        let mut chosen = None;
        ui.spacing_mut().item_spacing.y = 0.0;
        // only the rows in view are worked out, however many markets there are
        egui::ScrollArea::vertical().auto_shrink(false).show_rows(ui, row, self.feeds.len(), |ui, range| {
            for row_at in range {
                let i = self.order[row_at];
                let (r, resp) = ui.allocate_exact_size(vec2(ui.available_width(), row), Sense::click());
                if resp.clicked() { self.picked = i }
                if resp.double_clicked() { chosen = Some(i) }
                let fill = if resp.hovered() || self.picked == i { t.grid } else if row_at % 2 == 1 { t.panel } else { t.bg };
                ui.painter().rect_filled(r, 0.0, fill);
                let f = &mut self.feeds[i];
                let (px, chg) = (f.price(), f.day_change());
                let d = digits_for(px);
                cell(ui, r, 0, &f.name, t.fg);
                cell(ui, r, 1, &tf_name(f.native.tf), t.dim);
                cell(ui, r, 2, &commas(px, d), t.fg);
                cell(ui, r, 3, &if chg.is_finite() { format!("{chg:+.2}") } else { "--".into() }, if chg > 0.0 { t.up } else if chg < 0.0 { t.down } else { t.dim });
                cell(ui, r, 4, &commas(f.quote(&f.bid), d), t.dim);
                cell(ui, r, 5, &commas(f.quote(&f.ask), d), t.dim);
            }
        });
        if let Some(i) = chosen { self.show_chart(i, ui.ctx()) }
    }

    /// Every market at once, each a line in its own cell.
    fn draw_wall(&mut self, ui: &mut Ui) {
        let t = self.theme;
        let (all, resp) = ui.allocate_exact_size(ui.available_size(), Sense::click());
        let p = ui.painter_at(all);
        let n = self.feeds.len();
        let cols = ((n as f32 * all.width() / all.height()).sqrt().round() as usize).max(1);
        let (w, h) = (all.width() / cols as f32, all.height() / n.div_ceil(cols) as f32);
        let label = w >= 90.0 && h >= 40.0;
        let want = ((w - 6.0) as usize).max(8);
        let mut lines = Vec::with_capacity(n);
        for (i, k) in self.order.iter().enumerate() {
            let f = &mut self.feeds[*k];
            let cell = Rect::from_min_size(all.min + vec2((i % cols) as f32 * w, (i / cols) as f32 * h), vec2(w, h));
            let y = &f.native.close[f.i.saturating_sub(want)..f.i];
            if y.len() > 1 {
                let now = f.price();                    // the newest as far as it has got
                let at = |k: usize| if k + 1 == y.len() { now } else { y[k] };
                let (lo, hi) = (0..y.len()).map(at).fold((f64::INFINITY, f64::NEG_INFINITY), |a, v| (a.0.min(v), a.1.max(v)));
                let r = Rect::from_min_max(cell.min + vec2(3.0, if label { 15.0 } else { 3.0 }), cell.max - vec2(3.0, 3.0));
                let span = if hi > lo { hi - lo } else { 1.0 };
                let step = r.width() / (want - 1) as f32;
                let left = r.right() - step * (y.len() - 1) as f32;
                let pts: Vec<Pos2> = (0..y.len()).map(|k| pos2(left + step * k as f32, r.bottom() - ((at(k) - lo) / span) as f32 * r.height())).collect();
                lines.push(Shape::line(pts, Stroke::new(1.0, if now >= y[0] { t.up } else { t.down })));
            }
            if label {
                let chg = f.day_change();
                let short: String = f.name.chars().take((w / 9.0) as usize).collect();
                p.text(cell.min + vec2(4.0, 2.0), Align2::LEFT_TOP, short, mono(9.5), t.fg);
                if chg.is_finite() { p.text(cell.right_top() + vec2(-4.0, 2.0), Align2::RIGHT_TOP, format!("{chg:+.1}"), mono(9.5), if chg >= 0.0 { t.up } else { t.down }); }
            }
        }
        for c in 1..cols { p.vline(all.left() + c as f32 * w, all.y_range(), Stroke::new(1.0, t.grid)); }
        for r in 1..n.div_ceil(cols) { p.hline(all.x_range(), all.top() + r as f32 * h, Stroke::new(1.0, t.grid)); }
        p.extend(lines);
        let over = |q: Pos2| Some(((q.y - all.top()) / h) as usize * cols + ((q.x - all.left()) / w) as usize).and_then(|k| self.order.get(k).copied());
        if resp.double_clicked() && let Some(k) = resp.interact_pointer_pos().and_then(over) { self.show_chart(k, ui.ctx()) }
        else if let Some(k) = resp.hover_pos().and_then(over) { resp.on_hover_text_at_pointer(format!("{}  {}", self.feeds[k].name, commas(self.feeds[k].price(), digits_for(self.feeds[k].price())))); }
    }

    fn draw_charts(&mut self, ctx: &egui::Context) {
        let (t, area) = (self.theme, self.central);
        for i in 0..self.charts.len() {
            let id = self.chart_id(i);
            let f = &self.feeds[self.charts[i].feed];
            let title = f.path.file_name().unwrap_or_default().to_string_lossy().into_owned();
            let c = &mut self.charts[i];
            let mut open = true;
            let frame = egui::Frame::window(&ctx.global_style()).inner_margin(6.0);
            let mut w = egui::Window::new(RichText::new(title).size(11.5)).id(id).open(&mut open).frame(frame).constrain_to(area)
                .min_size([260.0, 170.0]).default_size([760.0, 420.0]).resizable(true);
            if let Some((r, frames)) = c.place.take() {
                if frames > 1 { c.place = Some((r, frames - 1)) }
                w = w.current_pos(r.min).fixed_size(r.size().max(vec2(200.0, 120.0)));
                ctx.request_repaint();
            }
            w.show(ctx, |ui| c.ui(ui, f, &t));
            c.open = open;
            if std::mem::take(&mut c.ask_indicators) { self.ind_box = Some(IndicatorsBox::new(Some(c.feed), &c.inds)) }
        }
        self.charts.retain(|c| c.open);
    }

    fn open_tester(&mut self) {
        if self.feeds.is_empty() { return self.say("open a data file first (Ctrl+O), then run a strategy on it") }
        if self.testing.is_some() { return self.say("a run is already going") }
        if self.tester.is_some() { return }
        let mut b = self.tester_memory.take().unwrap_or_default();
        b.choose(self.picked.min(self.feeds.len() - 1), &self.feeds, &self.charts);
        self.tester = Some(b);
    }

    fn windows(&mut self, ctx: &egui::Context) {
        if let Some(mut b) = self.tester.take() {
            match b.ui(ctx, &self.feeds, &self.charts, &self.theme) {
                dialogs::Answer::Open => self.tester = Some(b),
                dialogs::Answer::Cancel => self.tester_memory = Some(b),
                dialogs::Answer::Go((strategy, rules, feed, tf, live)) => match self.start_test(feed, tf, strategy, rules, live, ctx) {
                    Ok(()) => { self.wall &= !live; if live { self.show_chart(feed, ctx); let i = self.open_chart(feed); self.charts[i].set_tf(&self.feeds[feed], tf, ctx) } self.tester_memory = Some(b) }
                    Err(e) => { b.problem = e; self.tester = Some(b) }
                },
            }
        }
        if let Some(mut b) = self.ind_box.take() {
            match b.ui(ctx, &self.feeds, &self.theme) {
                dialogs::Answer::Open => self.ind_box = Some(b),
                dialogs::Answer::Cancel => {}
                dialogs::Answer::Go(v) => match b.feed {
                    Some(k) => for c in self.charts.iter_mut().filter(|c| c.feed == k) { c.set_indicators(v.clone()) },
                    None => { for c in &mut self.charts { c.set_indicators(v.clone()) } self.indicators = v }
                },
            }
        }
        for (k, r) in self.reports.iter_mut().enumerate() {
            if let Some(said) = dialogs::report(ctx, k, r, &self.theme) {
                match said { Ok(s) => self.note = (s, Instant::now() + Duration::from_secs(5)), Err(e) => self.errors.push(e) }
            }
        }
        // the last ones only: ids go by place, so close from the end
        while self.reports.last().is_some_and(|r| !r.open) { self.reports.pop(); }
        if !self.errors.is_empty() {
            let mut open = true;
            egui::Window::new("That did not work").collapsible(false).resizable(false).order(egui::Order::Foreground).anchor(Align2::CENTER_CENTER, [0.0, 0.0]).show(ctx, |ui| {
                ui.set_max_width(520.0);
                for e in self.errors.iter().take(20) { ui.label(e); }
                if self.errors.len() > 20 { ui.label(format!("and {} more", self.errors.len() - 20)); }
                open = !ui.button("OK").clicked();
            });
            if !open { self.errors.clear() }
        }
    }
}

/// A workspace is plain JSON somebody may have edited: skip what is not a
/// (name, period) this program knows.
fn indicator_list(v: &Value) -> Vec<(String, usize)> {
    v.as_array().into_iter().flatten().filter_map(|x| {
        let name = x[0].as_str().filter(|n| ta::LIST.iter().any(|l| l.0 == *n))?;
        Some((name.to_owned(), (x[1].as_u64()? as usize).clamp(1, ta::PERIOD_MAX)))
    }).collect()
}

impl eframe::App for App {
    fn ui(&mut self, ui: &mut Ui, _: &mut eframe::Frame) {
        let ctx = ui.ctx().clone();
        self.drain();
        self.drain_test();
        self.keys(&ctx);
        self.frame(&ctx);
        let t = self.theme;
        let bar = |c| egui::Frame::new().fill(c).inner_margin(egui::Margin::symmetric(8, 6));
        Panel::top("tools").frame(bar(t.panel)).show(ui, |ui| self.toolbar(ui));
        Panel::bottom("status").frame(bar(t.panel)).show(ui, |ui| self.status(ui));
        if self.watch {
            Panel::left("watch").frame(egui::Frame::new().fill(t.bg)).default_size(300.0).min_size(140.0).max_size(520.0).show(ui, |ui| self.watch_list(ui));
        }
        egui::CentralPanel::default().frame(egui::Frame::new().fill(t.canvas)).show(ui, |ui| {
            let area = ui.max_rect();
            // charts were tiled to the old size, before the window had one
            let grew = (area.size() - self.central.size()).length() > 1.0;
            let first = !self.central.is_positive();
            self.central = area;
            if first && grew { self.tile() }
            if self.feeds.is_empty() {
                ui.painter().text(area.center(), Align2::CENTER_CENTER, if self.loading() { "getting the markets ready..." } else { "no data loaded  -  Ctrl+O, or drop a file here" }, mono(12.0), t.dim);
            } else if self.wall { self.draw_wall(ui) } else { self.draw_charts(ui.ctx()) }
        });
        self.windows(&ctx);
        if self.note.1 > Instant::now() { ctx.request_repaint_after(Duration::from_millis(500)) }
    }

    fn on_exit(&mut self) {
        if let Some(t) = &self.testing { t.stop.store(true, Relaxed) }
        // a strategy or a conversion still going must not hold the window up
        std::process::exit(0);
    }
}
