//! One market's chart: candles or ticks, indicators, and a tester's trades.
use std::sync::Arc;
use std::sync::mpsc::{Receiver, channel};
use std::time::{Duration, Instant};

use eframe::egui::{self, Align2, Color32, CursorIcon, Mesh, Painter, Pos2, Rect, Sense, Shape, Stroke, Ui, pos2, vec2};

use super::theme::{Theme, mono, serif};
use crate::engine::{Bars, Feed, Partial, TICK, tf_name};
use crate::fmt::{at, commas, count, digits_for, g, time};
use crate::indicators::{self as ta, Line, Window};
use crate::loader::Kind;
use crate::tester::{Position, Trade};

const AXIS_W: f32 = 74.0;
const AXIS_H: f32 = 18.0;
const IND_EVERY: Duration = Duration::from_millis(100);
const SHOW: (f64, f64) = (20.0, 200_000.0);         // bars on screen, least and most

/// A tester run drawn on a chart.
#[derive(Clone)]
pub struct Marks { pub tf: f64, pub trades: Arc<Vec<Trade>>, pub open: Option<Position> }

pub struct Chart {
    pub feed: usize, pub tf: f64,
    /// The size a tick chart's candles have, also while it shows the ticks.
    pub candle: f64,
    pub follow: bool, pub inds: Vec<(String, usize)>, pub marks: Option<Marks>,
    /// Where to put the window on the next frame.
    pub place: Option<(Rect, u8)>,
    pub open: bool,
    bars: Arc<Bars>, coming: Option<Receiver<Arc<Bars>>>,
    show: f64,                      // bars across the chart
    right: f64,                     // bar index at its right edge, when not following
    range: Option<(f64, f64)>,      // prices, top to bottom
    partial: Partial,
    lines: Vec<(usize, Line)>, lines_for: (usize, usize, u64), lines_at: Instant,
    pub ask_indicators: bool,
}

/// The bars being drawn, the newest as far as it has got.
struct View<'a> { b: &'a Bars, n: usize, last: Option<[f64; 5]> }

impl View<'_> {
    fn at(&self, i: usize) -> [f64; 5] {
        if i + 1 == self.n && let Some(l) = self.last { return l }
        [self.b.open[i], self.b.high[i], self.b.low[i], self.b.close[i], self.b.vol.as_ref().map_or(f64::NAN, |v| v[i])]
    }
}

/// 1, 2 or 5 times a power of ten, at least `x`.
fn nice(x: f64) -> f64 {
    let p = 10f64.powf(x.log10().floor());
    [1.0, 2.0, 5.0, 10.0].iter().map(|k| k * p).find(|s| *s >= x * 0.999).unwrap_or(10.0 * p)
}

fn scale(r: Rect, (lo, hi): (f64, f64)) -> impl Fn(f64) -> f32 {
    move |p| r.bottom() - ((p - lo) / (hi - lo)) as f32 * r.height()
}

impl Chart {
    pub fn new(feed: usize, f: &Feed) -> Chart {
        // ticks with no bid and ask have no quotes to show: straight to candles
        let tf = if f.kind == Kind::Tick && !quoted(f) { 60.0 } else { f.native.tf };
        Chart { feed, tf, candle: 60.0, follow: true, inds: vec![], marks: None, place: None, open: true, bars: f.bars(tf), coming: None,
            show: 240.0, right: 0.0, range: None, partial: Partial::default(), lines: vec![], lines_for: (0, 0, 0), lines_at: Instant::now(), ask_indicators: false }
    }

    /// Bars of another size are added up on a worker; the old ones stay on
    /// screen until they are ready.
    pub fn set_tf(&mut self, f: &Feed, tf: f64, ctx: &egui::Context) {
        if tf == self.tf { return }
        self.tf = tf;
        if tf != TICK { self.candle = tf }
        let (send, take) = channel();
        let (make, ctx) = (f.maker(tf), ctx.clone());
        rayon::spawn(move || { let _ = send.send(make()); ctx.request_repaint(); });
        self.coming = Some(take);
    }

    pub fn set_follow(&mut self, on: bool, f: &Feed) {
        if !on && self.follow { self.right = f.reached(&self.bars) as f64 + 1.0 + self.show * 0.02 }
        self.follow = on;
        self.range = None;
    }

    pub fn set_indicators(&mut self, v: Vec<(String, usize)>) { self.inds = v; self.lines_for = (0, 0, 0); }

    fn head(&mut self, ui: &mut Ui, f: &Feed, t: &Theme) {
        ui.horizontal(|ui| {
            ui.label(egui::RichText::new(&f.name).font(serif(15.0)));
            ui.label(egui::RichText::new(if f.kind == Kind::Tick { "TICK" } else { "OHLC" }).size(10.0).color(t.dim));
            ui.with_layout(egui::Layout::right_to_left(egui::Align::Center), |ui| {
                if ui.button("Indicators").clicked() { self.ask_indicators = true }
                let mut follow = self.follow;
                if ui.checkbox(&mut follow, "Follow").on_hover_text("Keep the newest bar in view. Dragging the chart turns it off, a double-click on.").changed() {
                    self.set_follow(follow, f);
                }
                let mut tf = self.tf;
                let r = egui::ComboBox::from_id_salt("tf").width(64.0).selected_text(tf_name(tf)).show_ui(ui, |ui| {
                    for x in f.timeframes() {
                        let own = if x == f.native.tf { "  (file)" } else { "" };
                        ui.selectable_value(&mut tf, x, format!("{}{own}", tf_name(x)));
                    }
                });
                super::named(&r.response, "Timeframe");
                if f.kind == Kind::Tick {
                    let ticks = if quoted(f) { "Quotes" } else { "Ticks" };
                    let r = egui::ComboBox::from_id_salt("view").width(76.0).selected_text(if tf == TICK { ticks } else { "Candles" }).show_ui(ui, |ui| {
                        if ui.selectable_label(tf == TICK, ticks).clicked() { tf = TICK }
                        if ui.selectable_label(tf != TICK, "Candles").on_hover_text("Built from the ticks, forming as each one arrives").clicked() && tf == TICK { tf = self.candle }
                    });
                    super::named(&r.response, "View");
                }
                self.set_tf(f, tf, ui.ctx());
            });
        });
    }

    fn readout(&self, ui: &mut Ui, f: &Feed, v: &View, t: &Theme) {
        let d = digits_for(f.price());
        let mut job = egui::text::LayoutJob::default();
        let mut put = |name: &str, val: String, c: Color32| {
            let fmt = |c| egui::TextFormat { font_id: mono(11.5), color: c, ..Default::default() };
            if !name.is_empty() { job.append(name, 0.0, fmt(t.dim)); job.append(" ", 0.0, fmt(t.dim)) }
            job.append(&val, 0.0, fmt(c));
            job.append("   ", 0.0, fmt(c));
        };
        let px = |x: f64| commas(x, d);
        if f.kind == Kind::Tick {
            let (bid, ask) = (f.quote(&f.bid), f.quote(&f.ask));
            if f.bid.is_some() || f.ask.is_some() {
                put("BID", px(bid), t.up);
                put("ASK", px(ask), t.down);
                put("SPR", px(ask - bid), t.fg);
            }
        }
        if self.bars.tf != TICK && v.n > 0 {
            let [o, h, l, _, vol] = v.at(v.n - 1);
            for (k, x) in [("O", o), ("H", h), ("L", l)] { put(k, px(x), t.fg) }
            if vol.is_finite() { put("V", commas(vol, 0), t.fg) }
        }
        put("LAST", px(f.price()), t.accent);
        put("", f.last_ts().map_or("--".into(), |x| time(x, if f.kind == Kind::Tick { "%m-%d %H:%M:%S%.3f" } else { "%Y-%m-%d %H:%M" })), t.dim);
        put(if self.bars.tf == TICK { "TICKS" } else { "BARS" }, count(v.n), t.fg);
        if f.done() { put("", "END".into(), t.down) }
        else if self.bars.tf != TICK && v.n > 0 && let Some(now) = f.t {
            let left = self.bars.ts[v.n - 1] + self.bars.tf - now;
            if left > 0.0 { put("closes in", clock(left), t.dim) }
        }
        ui.add(egui::Label::new(job).truncate());
    }

    pub fn ui(&mut self, ui: &mut Ui, f: &Feed, t: &Theme) {
        if let Some(b) = self.coming.as_ref().and_then(|c| c.try_recv().ok()) {
            self.bars = b;
            self.coming = None;
            self.partial = Partial::default();
            (self.range, self.lines_for) = (None, (0, 0, 0));
            self.right = f.reached(&self.bars) as f64 + 1.0 + self.show * 0.02;
        }
        self.head(ui, f, t);
        let bars = self.bars.clone();
        let n = f.reached(&bars);
        let last = match n {
            0 => None,
            _ if bars.starts.is_none() => f.last().map(|l| [l.open, l.high, l.low, l.close, bars.vol.as_ref().map_or(f64::NAN, |v| v[n - 1] * f.part())]),
            _ => self.partial.read(f, &bars).map(|(l, v)| [l.open, l.high, l.low, l.close, v]),
        };
        let v = View { b: &bars, n, last };
        self.readout(ui, f, &v, t);

        let (all, resp) = ui.allocate_exact_size(ui.available_size().max(vec2(120.0, 60.0)), Sense::click_and_drag());
        let p = ui.painter_at(all);
        p.rect_filled(all, 0.0, t.plot);
        let plot_w = all.width() - AXIS_W;
        self.pan(ui, &resp, f, n, plot_w);

        // which bars
        let x1 = if self.follow { n as f64 + (self.show * 0.02).max(1.0) } else { self.right };
        let x0 = x1 - self.show;
        let lo = x0.floor().max(0.0) as usize;
        let hi = (x1.ceil().max(0.0) as usize).min(n);
        let lo = lo.min(hi);
        let show = self.show;
        let x = |i: f64| all.left() + ((i + 0.5 - x0) / show) as f32 * plot_w;

        // the price above, a pane under it for each oscillator
        let panes: Vec<&(String, usize)> = self.inds.iter().filter(|i| ta::own_pane(&i.0)).collect();
        let share = (all.height() - AXIS_H) / (3.0 + panes.len() as f32);
        let price = Rect::from_min_size(all.min, vec2(plot_w, share * 3.0));
        let pane = |k: usize| Rect::from_min_size(pos2(all.left(), price.bottom() + share * k as f32), vec2(plot_w, share));
        self.time_axis(&p, all, x0, lo, hi, &x, t);

        // prices in view, a bin of bars to every three pixels at most
        let per = if bars.tf == TICK { 1.0 } else { 3.0 };
        let bin = ((self.show * per / plot_w as f64).ceil() as usize).max(1);
        let quotes = (bars.tf == TICK && bin == 1).then_some((f.bid.as_deref(), f.ask.as_deref())).and_then(|(b, a)| Some((b?, a?)));
        let mut cells: Vec<(f64, [f64; 4])> = vec![];           // middle, open high low close
        let mut i = lo;
        while i < hi {
            let end = ((i / bin + 1) * bin).min(hi);
            let mut c = v.at(i);
            for j in i + 1..end {
                let b = v.at(j);
                c = [c[0], c[1].max(b[1]), c[2].min(b[2]), b[3], 0.0];
            }
            cells.push(((i + end - 1) as f64 / 2.0, [c[0], c[1], c[2], c[3]]));
            i = end;
        }
        let (mut low, mut high) = (f64::INFINITY, f64::NEG_INFINITY);
        for (_, c) in &cells { low = low.min(c[2]); high = high.max(c[1]) }
        if let Some((bid, ask)) = quotes {
            for i in lo..hi { low = low.min(bid[i]); high = high.max(ask[i]) }
        }
        if low > high { (low, high) = (0.0, 1.0) }
        let pad = if high > low { (high - low) * 0.08 } else { (high.abs() * 1e-4).max(1e-9) };
        let (want_lo, want_hi) = (low - pad, high + pad);
        // hold the scale until the price leaves it or it is twice too tall: one
        // that moves every frame cannot be read
        let keep = self.range.is_some_and(|(a, b)| want_lo >= a && want_hi <= b && (want_hi - want_lo) * 2.0 >= b - a);
        if !keep { self.range = Some((want_lo - pad, want_hi + pad)) }
        let range = self.range.unwrap();
        let y = scale(price, range);
        let digits = digits_for(f.price());
        value_axis(&p, price, range, digits, t);

        let on = p.with_clip_rect(price);
        if n == 0 {
            on.text(price.center(), Align2::CENTER_CENTER, "press Play", mono(12.0), t.dim);
        } else if bars.tf == TICK {
            let step = |v: &dyn Fn(usize) -> f64, c: Color32| {
                let mut pts: Vec<Pos2> = vec![];
                for i in lo..hi {
                    let q = pos2(x(i as f64), y(v(i)));
                    if let Some(l) = pts.last().copied() { pts.push(pos2(q.x, l.y)) }
                    pts.push(q);
                }
                if let Some(l) = pts.last().copied() { pts.push(pos2(x(hi as f64 - 0.5), l.y)) }
                on.add(Shape::line(pts, Stroke::new(1.2, c)));
            };
            match quotes {
                Some((bid, ask)) => { step(&|i| bars.close[i], t.accent.gamma_multiply(0.45)); step(&|i| bid[i], t.up); step(&|i| ask[i], t.down) }
                None if bin == 1 => step(&|i| bars.close[i], t.accent),
                None => {
                    let pts = cells.iter().flat_map(|(i, c)| c.map(|p| pos2(x(*i), y(p)))).collect();
                    on.add(Shape::line(pts, Stroke::new(1.2, t.accent)));
                }
            }
        } else {
            let half = ((bin as f64 / self.show) as f32 * plot_w * 0.35).max(0.5);
            let mut m = Mesh::default();
            m.reserve_vertices(cells.len() * 8);
            for (i, [o, h, l, c]) in &cells {
                let colour = if c >= o { t.up } else { t.down };
                let cx = x(*i);
                m.add_colored_rect(Rect::from_min_max(pos2(cx - 0.5, y(*h)), pos2(cx + 0.5, y(*l))), colour);
                let (a, b) = (y(o.max(*c)), y(o.min(*c)));
                m.add_colored_rect(Rect::from_min_max(pos2(cx - half, a), pos2(cx + half, b.max(a + 1.0))), colour);
            }
            on.add(Shape::mesh(m));
        }

        self.indicators(&v, lo, hi);
        let mut used = [0usize; 64];
        for (colour, (which, (label, line))) in self.lines.iter().enumerate() {
            let c = t.curves[colour % t.curves.len()];
            let (name, _) = &self.inds[*which];
            let start = hi.saturating_sub(line.len());
            let at = |i: usize| i.checked_sub(start).and_then(|k| line.get(k)).copied().unwrap_or(f64::NAN);
            let step = ((self.show / plot_w as f64).ceil() as usize).max(1);
            let draw = |on: &Painter, y: &dyn Fn(f64) -> f32| {
                let mut run: Vec<Pos2> = vec![];
                for i in (lo..hi).step_by(step).chain((hi > lo).then(|| hi - 1)) {
                    let v = at(i);
                    if v.is_finite() { run.push(pos2(x(i as f64), y(v))) }
                    else if run.len() > 1 { on.add(Shape::line(std::mem::take(&mut run), Stroke::new(1.2, c))); }
                    else { run.clear() }
                }
                if run.len() > 1 { on.add(Shape::line(run, Stroke::new(1.2, c))); }
            };
            if !ta::own_pane(name) { draw(&on, &y); continue }
            let k = self.inds[..*which].iter().filter(|i| ta::own_pane(&i.0)).count();
            let r = pane(k).shrink2(vec2(0.0, 2.0));
            let (mut a, mut b) = (f64::INFINITY, f64::NEG_INFINITY);
            for (w, (_, l)) in &self.lines {
                if w == which { for v in l[l.len().saturating_sub(hi - lo)..].iter().filter(|v| v.is_finite()) { a = a.min(*v); b = b.max(*v) } }
            }
            if a > b { continue }
            if b - a < 1e-12 { a -= 1.0; b += 1.0 }
            let range = (a - (b - a) * 0.08, b + (b - a) * 0.08);
            if used[k % 64] == 0 {
                p.hline(all.x_range(), r.top() - 2.0, Stroke::new(1.0, t.line));
                value_axis(&p, r, range, if b - a >= 20.0 { 0 } else if b - a > 0.5 { 2 } else { 5 }, t);
            }
            draw(&p.with_clip_rect(r), &scale(r, range));
            p.text(r.left_top() + vec2(6.0, 2.0 + 11.0 * used[k % 64] as f32), Align2::LEFT_TOP, label, mono(9.5), c);
            used[k % 64] += 1;
        }

        self.trades(&on, &bars, n, lo, hi, &x, &y, t);

        // the last price, on the axis
        let px = f.price();
        if px.is_finite() && price.y_range().contains(y(px)) {
            on.extend(Shape::dashed_line(&[pos2(price.left(), y(px)), pos2(price.right(), y(px))], Stroke::new(1.0, t.mark), 5.0, 4.0));
            tag(&p, pos2(price.right() + 2.0, y(px)), &commas(px, digits), t.accent, t.on_accent);
        }
        // a cross under the pointer, and what it is over
        if let Some(q) = resp.hover_pos().filter(|q| q.x < price.right() && n > 0) {
            let s = Stroke::new(1.0, t.dim.gamma_multiply(0.6));
            p.vline(q.x, egui::Rangef::new(all.top(), all.bottom() - AXIS_H), s);
            if price.contains(q) {
                p.hline(price.x_range(), q.y, s);
                let at = range.0 + (price.bottom() - q.y) as f64 / price.height() as f64 * (range.1 - range.0);
                tag(&p, pos2(price.right() + 2.0, q.y), &commas(at, digits), t.line, t.fg);
            }
            let i = (x0 + ((q.x - all.left()) / plot_w) as f64 * self.show).floor();
            if i >= 0.0 && (i as usize) < n {
                let i = i as usize;
                let [o, h, l, c, _] = v.at(i);
                let when = time(bars.ts[i], if bars.tf == TICK { "%Y-%m-%d %H:%M:%S%.3f" } else { "%Y-%m-%d %H:%M" });
                let text = if bars.tf == TICK { format!("{when}   {}", commas(c, digits)) }
                    else { format!("{when}   O {}  H {}  L {}  C {}", commas(o, digits), commas(h, digits), commas(l, digits), commas(c, digits)) };
                p.text(price.left_top() + vec2(6.0, 4.0), Align2::LEFT_TOP, text, mono(10.5), t.dim);
            }
        }
        if self.coming.is_some() { p.text(price.center_top() + vec2(0.0, 22.0), Align2::CENTER_TOP, format!("building {} bars...", tf_name(self.tf)), mono(11.0), t.accent); }
    }

    fn pan(&mut self, ui: &Ui, resp: &egui::Response, f: &Feed, n: usize, width: f32) {
        if resp.double_clicked() { self.set_follow(true, f) }
        let drag = resp.drag_delta().x;
        if drag != 0.0 {
            if self.follow { self.set_follow(false, f) }
            ui.ctx().set_cursor_icon(CursorIcon::Grabbing);
            self.right = (self.right - drag as f64 / width as f64 * self.show).clamp(2.0, n as f64 + self.show * 0.9);
        }
        if resp.hovered() {
            let turn = ui.input(|i| i.smooth_scroll_delta().y);
            if turn != 0.0 {
                let new = (self.show * (-turn as f64 * 0.0045).exp()).clamp(SHOW.0, SHOW.1);
                // around the pointer, unless the tape is being followed
                if let (false, Some(q)) = (self.follow, resp.hover_pos()) {
                    let away = 1.0 - ((q.x - resp.rect.left()) / width) as f64;
                    self.right += (new - self.show) * away;
                }
                self.show = new;
            }
        }
    }

    /// Work the indicators out over what is on screen and its run-up.  Ten
    /// times a second does: they are the dearest thing here and barely move.
    fn indicators(&mut self, v: &View, lo: usize, hi: usize) {
        let key = (lo, hi, self.show.to_bits() ^ self.inds.len() as u64);
        if self.inds.is_empty() || hi == 0 { self.lines.clear(); return }
        if key == self.lines_for && self.lines_at.elapsed() < IND_EVERY { return }
        (self.lines_for, self.lines_at) = (key, Instant::now());
        self.lines.clear();
        for (k, (name, n)) in self.inds.iter().enumerate() {
            let start = lo.saturating_sub(ta::warmup(*n));
            let mut w = Window { open: vec![], high: vec![], low: vec![], close: vec![], vol: vec![] };
            for i in start..hi {
                let [o, h, l, c, vol] = v.at(i);
                w.open.push(o); w.high.push(h); w.low.push(l); w.close.push(c); w.vol.push(vol);
            }
            self.lines.extend(ta::compute(name, &w, *n, lo - start).into_iter().map(|l| (k, l)));
        }
    }

    /// Entries and exits, only as far as the replay has got.
    #[allow(clippy::too_many_arguments)]
    fn trades(&self, on: &Painter, b: &Bars, n: usize, lo: usize, hi: usize, x: &dyn Fn(f64) -> f32, y: &dyn Fn(f64) -> f32, t: &Theme) {
        let Some(m) = self.marks.as_ref().filter(|m| m.tf == b.tf) else { return };
        let arrow = |i: usize, px: f64, long: bool| {
            let (c, d) = (pos2(x(i as f64), y(px)), if long { 1.0 } else { -1.0 });
            on.add(Shape::convex_polygon(vec![c, c + vec2(5.5, 9.0 * d), c + vec2(-5.5, 9.0 * d)], t.accent, Stroke::new(1.0, t.plot)));
        };
        let from = m.trades.partition_point(|t| t.exit_i < lo);
        for tr in m.trades[from..].iter().take_while(|t| t.entry_i < hi) {
            let over = tr.exit_i < n;
            if over {
                let c = if tr.pnl > 0.0 { t.up } else { t.down };
                on.line_segment([pos2(x(tr.entry_i as f64), y(tr.entry)), pos2(x(tr.exit_i as f64), y(tr.exit))], Stroke::new(1.0, c.gamma_multiply(0.7)));
                on.circle(pos2(x(tr.exit_i as f64), y(tr.exit)), 4.0, c, Stroke::new(1.0, t.plot));
            }
            arrow(tr.entry_i, tr.entry, tr.long);
        }
        if let Some(p) = &m.open && p.side != 0 { arrow(p.i, p.entry, p.side > 0) }
    }

    #[allow(clippy::too_many_arguments)]
    fn time_axis(&self, p: &Painter, all: Rect, x0: f64, lo: usize, hi: usize, x: &dyn Fn(f64) -> f32, t: &Theme) {
        let base = all.bottom() - AXIS_H;
        p.hline(all.x_range(), base, Stroke::new(1.0, t.line));
        if hi <= lo { return }
        let ts = &self.bars.ts;
        let span = ts[hi - 1] - ts[lo];
        let form = if span > 180.0 * 86400.0 { "%Y-%m" } else if span > 2.0 * 86400.0 { "%m-%d" }
            else if span > 3.0 * 3600.0 { "%d %H:%M" } else { "%H:%M:%S" };
        let step = nice(self.show * 90.0 / (all.width() - AXIS_W) as f64).max(1.0) as usize;
        let first = (x0.max(0.0) as usize).next_multiple_of(step);
        for i in (first..hi).step_by(step) {
            let q = x(i as f64);
            if q > all.right() - AXIS_W { break }
            p.vline(q, egui::Rangef::new(all.top(), base), Stroke::new(1.0, t.grid));
            if let Some(d) = at(ts[i]) { p.text(pos2(q, base + 3.0), Align2::CENTER_TOP, d.format(form), mono(9.5), t.dim); }
        }
    }
}

fn quoted(f: &Feed) -> bool { f.bid.is_some() && f.ask.is_some() }

fn value_axis(p: &Painter, r: Rect, (lo, hi): (f64, f64), digits: usize, t: &Theme) {
    let step = nice((hi - lo) * 34.0 / r.height().max(1.0) as f64);
    let y = scale(r, (lo, hi));
    let digits = digits.max((-step.log10().floor()).max(0.0) as usize).min(8);
    let mut v = (lo / step).ceil() * step;
    while v <= hi {
        p.hline(r.x_range(), y(v), Stroke::new(1.0, t.grid));
        p.text(pos2(r.right() + 6.0, y(v)), Align2::LEFT_CENTER, commas(v, digits), mono(9.5), t.dim);
        v += step;
    }
    p.vline(r.right(), r.y_range(), Stroke::new(1.0, t.line));
}

fn tag(p: &Painter, at: Pos2, text: &str, fill: Color32, ink: Color32) {
    let g = p.layout_no_wrap(text.to_owned(), mono(9.5), ink);
    let r = Rect::from_min_size(at - vec2(0.0, g.size().y / 2.0 + 2.0), g.size() + vec2(8.0, 4.0));
    p.rect_filled(r, 2.0, fill);
    p.galley(r.min + vec2(4.0, 2.0), g, ink);
}

fn clock(sec: f64) -> String {
    let s = sec.ceil() as u64;
    if s >= 3600 { format!("{}:{:02}:{:02}", s / 3600, s % 3600 / 60, s % 60) } else { format!("{}:{:02}", s / 60, s % 60) }
}

/// The report's equity curve, with buying and holding beside it.
pub fn curve(ui: &mut Ui, r: &crate::tester::Report, t: &Theme) {
    let (rect, _) = ui.allocate_exact_size(ui.available_size().max(vec2(320.0, 220.0)), Sense::hover());
    let p = ui.painter_at(rect);
    p.rect_filled(rect, 0.0, t.plot);
    let plot = Rect::from_min_max(rect.min + vec2(0.0, 16.0), rect.max - vec2(AXIS_W, AXIS_H));
    let (eq, c) = (&r.equity[r.from..], &r.bars.close[r.from..r.equity.len()]);
    if eq.len() < 2 { return }
    let capital = r.rules.capital;
    let hold = |i: usize| capital * c[i] / c[0];
    let step = (eq.len() / 2000).max(1);
    let idx = || (0..eq.len()).step_by(step).chain([eq.len() - 1]);
    let (lo, hi) = idx().flat_map(|i| [eq[i], hold(i)]).filter(|v| v.is_finite()).fold((capital, capital), |a, v| (a.0.min(v), a.1.max(v)));
    let pad = ((hi - lo) * 0.06).max(capital * 1e-6);
    let range = (lo - pad, hi + pad);
    value_axis(&p, plot, range, 0, t);
    let y = scale(plot, range);
    let x = |i: usize| plot.left() + i as f32 / (eq.len() - 1) as f32 * plot.width();
    for k in 0..=4 {
        let i = (eq.len() - 1) * k / 4;
        let a = [Align2::LEFT_TOP, Align2::CENTER_TOP, Align2::CENTER_TOP, Align2::CENTER_TOP, Align2::RIGHT_TOP][k];
        p.text(pos2(x(i), plot.bottom() + 3.0), a, time(r.bars.ts[r.from + i], "%Y-%m-%d"), mono(9.5), t.dim);
    }
    p.extend(Shape::dashed_line(&[pos2(plot.left(), y(capital)), pos2(plot.right(), y(capital))], Stroke::new(1.0, t.dim), 5.0, 4.0));
    p.add(Shape::line(idx().filter(|i| hold(*i).is_finite()).map(|i| pos2(x(i), y(hold(i)))).collect(), Stroke::new(1.0, t.last)));
    p.add(Shape::line(idx().map(|i| pos2(x(i), y(eq[i]))).collect(), Stroke::new(1.5, t.accent)));
    p.text(rect.min + vec2(6.0, 3.0), Align2::LEFT_TOP, "strategy", mono(10.0), t.accent);
    p.text(rect.min + vec2(70.0, 3.0), Align2::LEFT_TOP, "buy and hold", mono(10.0), t.last);
    p.text(rect.min + vec2(160.0, 3.0), Align2::LEFT_TOP, format!("from {}", g(capital, 10)), mono(10.0), t.dim);
}
