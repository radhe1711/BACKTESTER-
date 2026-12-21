//! Runs a strategy over a market's bars and reports what it did.
//!
//! One pass in time order.  A signal on a bar is filled at the *next* bar's
//! open, so a strategy cannot trade on a price it would not have known.  The
//! backtest and the forward test are the same `Run`: one drains it at once,
//! the other moves it a bar at a time as the replay gets there.

use std::io::{self, Write};
use std::sync::Arc;

use chrono::{TimeZone, Timelike};
use chrono_tz::Tz;

use crate::engine::{Bars, Feed, TICK};
use crate::fmt::{commas, count, g, span, stamp};
use crate::loader::{Kind, Res};
use crate::strategy::Signal;

const YEAR: f64 = 365.2425 * 86400.0;

/// Every rule, its default, and what it means.  The window shows this table,
/// so it is the only place a rule is described.
pub const RULES: &[(&str, &str, &str)] = &[
    ("capital", "100000", "Starting equity."),
    ("size", "100%", "Per trade: a percent of equity, or a fixed quantity."),
    ("stop loss", "0", "Percent from entry. 0 is none."),
    ("take profit", "0", "Percent from entry. 0 is none."),
    ("trailing stop", "0", "Percent from the best price so far. 0 is none."),
    ("max drawdown", "0", "Percent. Trading stops for good when breached. 0 is none."),
    ("commission", "0", "Percent of the traded value, each side."),
    ("slippage", "0", "Percent of the price, each side, always against you."),
    ("spread", "0", "Price units, or a percent of the price. Half on each fill. A file with bid and ask uses its own."),
    ("latency", "0", "Milliseconds from a signal to its fill. Tick files only."),
    ("lot size", "0", "Units in one lot, so `size` can be given in lots. 0 is none."),
    ("max exposure", "0", "Percent of equity a position may be worth. It shrinks the size to fit. 0 is no cap."),
    ("pnl currency", "quote", "quote: profit in the price's own currency. base: divided by the exit price, for USDJPY and such."),
    ("long only", "no", "Refuse short signals."),
    ("exit at close", "no", "Close every position at the close of its own bar."),
    ("no trade", "", "Refuse a fill in these hours, e.g. 00:00-05:00 Asia/Kolkata."),
    ("max gap", "0", "Bars. A wider hole in the data cancels the order and closes the position before it. 0 is none."),
    ("max trades", "0", "Stop after this many trades. 0 is no limit."),
    ("report timezone", "UTC", "Zone for the times in the report and the saved CSV."),
];

pub fn template() -> String {
    let rows: Vec<String> = RULES.iter().map(|(k, v, why)| format!("{k:<15} = {v:<8} # {why}")).collect();
    format!("# Rules. One per line, key = value. Delete a line for its default.\n{}", rows.join("\n"))
}

#[derive(Clone, Debug)]
pub struct Rules {
    pub capital: f64, pub size: f64, pub size_pct: bool,
    pub stop: f64, pub target: f64, pub trail: f64, pub max_dd: f64,
    pub commission: f64, pub slippage: f64, pub spread: f64, pub spread_pct: bool, pub latency: f64,
    pub lot: f64, pub max_exposure: f64, pub base_ccy: bool, pub long_only: bool, pub at_close: bool,
    /// Seconds past midnight, from and to, and whose midnight.
    pub no_trade: Option<(u32, u32, Tz)>,
    pub max_gap: f64, pub max_trades: usize, pub zone: Tz,
}

impl Default for Rules { fn default() -> Rules { Rules::parse("").unwrap().0 } }

fn num(text: &str, key: &str) -> Res<f64> {
    let s = text.trim().replace([',', '_'], "").to_lowercase();
    let s = ["%", "lots", "lot", "ms"].iter().find_map(|x| s.strip_suffix(x)).unwrap_or(&s).trim().to_owned();
    let x: f64 = s.parse().map_err(|_| format!("rule '{key}': '{text}' is not a number"))?;
    if !x.is_finite() { return Err(format!("rule '{key}': '{text}' is not a number")) }
    if x < 0.0 { return Err(format!("rule '{key}': must not be negative")) }
    Ok(x)
}

fn flag(text: &str, key: &str) -> Res<bool> {
    match &text.trim().to_lowercase()[..] {
        "yes" | "true" | "on" | "1" | "y" => Ok(true),
        "no" | "false" | "off" | "0" | "n" | "" => Ok(false),
        _ => Err(format!("rule '{key}': '{text}' is not yes or no")),
    }
}

fn zone(name: &str, key: &str) -> Res<Tz> {
    let name = name.trim();
    if name.is_empty() { return Ok(Tz::UTC) }
    chrono_tz::TZ_VARIANTS.iter().find(|z| z.name().eq_ignore_ascii_case(name)).copied().ok_or_else(|| format!(
        "rule '{key}': '{name}' is not a time zone. Try UTC, Asia/Kolkata, Europe/Athens or America/New_York."))
}

/// "22:00-02:00 Asia/Kolkata" is the four hours around midnight there.
fn window(text: &str, key: &str) -> Res<Option<(u32, u32, Tz)>> {
    let s = text.trim();
    if s.is_empty() { return Ok(None) }
    let (hours, tz) = s.split_once(' ').unwrap_or((s, ""));
    let tz = zone(tz, key)?;
    let (a, b) = hours.split_once('-').ok_or_else(|| format!("rule '{key}': '{text}' must be HH:MM-HH:MM, and may end with a time zone"))?;
    let at = |h: &str| -> Res<u32> {
        let (hh, mm) = h.split_once(':').unwrap_or((h, "0"));
        match (hh.trim().parse::<u32>(), mm.trim().parse::<u32>()) {
            (Ok(h), Ok(m)) if h <= 24 && m < 60 => Ok(h * 3600 + m * 60),
            _ => Err(format!("rule '{key}': '{h}' is not a time of day")),
        }
    };
    let (a, b) = (at(a)?, at(b)?);
    if a == b { return Err(format!("rule '{key}': '{text}' is an empty window")) }
    Ok(Some((a, b, tz)))
}

impl Rules {
    /// `key = value` lines.  Also hands back the lines that are not rules: a
    /// typo in a stop loss must not pass quietly.
    pub fn parse(text: &str) -> Res<(Rules, Vec<String>)> {
        let mut v: Vec<(&str, String)> = RULES.iter().map(|r| (r.0, r.1.to_owned())).collect();
        let mut unknown = vec![];
        for line in text.lines().map(|l| l.split('#').next().unwrap().trim()).filter(|l| !l.is_empty()) {
            let Some((key, val)) = line.split_once('=').or_else(|| line.split_once(':')) else { unknown.push(line.to_owned()); continue };
            let key = key.replace('_', " ").to_lowercase().split_whitespace().collect::<Vec<_>>().join(" ");
            match v.iter_mut().find(|r| r.0 == key) {
                Some(r) => r.1 = val.trim().to_owned(),
                None => unknown.push(key),
            }
        }
        let get = |k: &str| &v.iter().find(|r| r.0 == k).unwrap().1[..];
        let n = |k: &str| num(get(k), k);
        let r = Rules {
            capital: n("capital")?, size: n("size")?, size_pct: get("size").trim_end().ends_with('%'),
            stop: n("stop loss")? / 100.0, target: n("take profit")? / 100.0, trail: n("trailing stop")? / 100.0,
            max_dd: n("max drawdown")?, commission: n("commission")? / 100.0, slippage: n("slippage")? / 100.0,
            spread: n("spread")?, spread_pct: get("spread").trim_end().ends_with('%'), latency: n("latency")? / 1000.0,
            lot: n("lot size")?, max_exposure: n("max exposure")?,
            base_ccy: match &get("pnl currency").to_lowercase()[..] { "base" => true, "quote" => false,
                _ => return Err("rule 'pnl currency': must be 'quote' or 'base'".into()) },
            long_only: flag(get("long only"), "long only")?, at_close: flag(get("exit at close"), "exit at close")?,
            no_trade: window(get("no trade"), "no trade")?, max_gap: n("max gap")?, max_trades: n("max trades")? as usize,
            zone: zone(get("report timezone"), "report timezone")?,
        };
        if r.capital <= 0.0 { return Err("rule 'capital': must be above zero".into()) }
        if r.size <= 0.0 { return Err("rule 'size': must be above zero".into()) }
        if r.max_dd > 100.0 { return Err("rule 'max drawdown': must be a percent between 0 and 100".into()) }
        Ok((r, unknown))
    }
}

/// The bars to trade, with what is known inside them.
pub struct Series {
    pub bars: Arc<Bars>,
    pub spread: Option<Vec<f64>>,
    /// The ticks the bars were made of, which say whether the stop or the
    /// target came first, and at what price.
    pub ticks: Option<Bars>,
}

impl Series {
    pub fn of(feed: &Feed, bars: Arc<Bars>) -> Series {
        let ticks = (feed.kind == Kind::Tick && bars.tf != TICK).then(|| feed.native.clone());
        Series { spread: feed.spread(&bars), ticks, bars }
    }
}

#[derive(Clone, Debug)]
pub struct Trade {
    pub long: bool, pub entry_ts: f64, pub exit_ts: f64, pub entry: f64, pub exit: f64, pub qty: f64,
    pub pnl: f64, pub pnl_pct: f64, pub fee: f64, pub reason: &'static str, pub equity: f64,
    pub entry_i: usize, pub exit_i: usize,
}

#[derive(Clone, Copy, Default)]
pub struct Position { pub side: i32, pub qty: f64, pub entry: f64, pub ts: f64, pub i: usize, stop: f64, target: f64, best: f64, trailed: bool }

/// A strategy part of the way through a market.
pub struct Run {
    pub rules: Rules, s: Series, signal: Box<dyn Signal>,
    pub trades: Vec<Trade>,
    /// Equity at the close of each bar so far.
    pub equity: Vec<f64>,
    pub pos: Position,
    /// Why it stopped before the data did.
    pub note: String,
    pub finished: bool,
    /// Bars before this are history: readable, not tradable.
    from: usize,
    realized: f64, peak: f64,
    /// (side, size, earliest time it can be filled)
    pending: Option<(i32, f64, f64)>,
    opened: usize,          // bars whose open has been dealt with
    row: usize,             // the tick this bar's position was opened on
    step: f64,
}

impl Run {
    pub fn new(s: Series, signal: Box<dyn Signal>, rules: Rules, from: usize) -> Run {
        let ts = &s.bars.ts;
        let step = if rules.max_gap > 0.0 { median_gap(ts) } else { 0.0 };
        let (capital, n) = (rules.capital, s.bars.len());
        let mut r = Run { rules, s, signal, trades: vec![], equity: Vec::with_capacity(n), pos: Position::default(), note: String::new(),
            finished: false, from, realized: capital, peak: capital, pending: None, opened: 1, row: 0, step };
        r.equity.push(capital);               // the first bar only opens the file
        if n < 2 { r.note = "needs at least two bars".into(); r.finished = true }
        r
    }

    pub fn bars(&self) -> &Bars { &self.s.bars }

    fn half(&self, i: usize, px: f64) -> f64 {
        let r = &self.rules;
        // a rule somebody typed wins over the file's own quotes
        if r.spread > 0.0 { return if r.spread_pct { px * r.spread / 200.0 } else { r.spread / 2.0 } }
        self.s.spread.as_ref().map_or(0.0, |s| s[i] / 2.0)
    }

    /// What an order really gets: the far side of the spread, then slippage.
    fn fill(&self, px: f64, side: i32, i: usize) -> f64 {
        let side = side as f64;
        (px + side * self.half(i, self.s.bars.open[i])) * (1.0 + side * self.rules.slippage)
    }

    fn close(&mut self, px: f64, i: usize, ts: f64, reason: &'static str) {
        let (p, r) = (self.pos, &self.rules);
        let px = self.fill(px, -p.side, i);
        let fee = p.qty * (p.entry + px) * r.commission;
        let gross = p.side as f64 * p.qty * (px - p.entry) - fee;
        // For USDJPY the profit is yen and the account dollars; dividing by
        // the exit rate is what turns one into the other.
        let pnl = if r.base_ccy && px != 0.0 { gross / px } else { gross };
        self.realized += pnl;
        self.trades.push(Trade {
            long: p.side > 0, entry_ts: p.ts, exit_ts: ts, entry: p.entry, exit: px, qty: p.qty, pnl, fee,
            pnl_pct: if p.qty * p.entry != 0.0 { 100.0 * gross / (p.qty * p.entry) } else { 0.0 },
            reason, equity: self.realized, entry_i: p.i, exit_i: i,
        });
        self.pos = Position::default();
    }

    fn enter(&mut self, px: f64, i: usize, ts: f64, side: i32, mult: f64) {
        let px = self.fill(px, side, i);
        let r = &self.rules;
        #[allow(clippy::neg_cmp_op_on_partial_ord)]             // no price, or not one to trade at
        if !(px > 0.0) { return }
        let mut qty = mult * if r.size_pct { self.realized * r.size / 100.0 / px } else { r.size * if r.lot > 0.0 { r.lot } else { 1.0 } };
        if r.max_exposure > 0.0 { qty = qty.min(self.realized * r.max_exposure / 100.0 / px) }
        if !(qty > 0.0 && qty.is_finite()) { return }
        let d = side as f64;
        let level = |on: f64, x: f64| if on > 0.0 { x } else { 0.0 };
        let near = if r.trail > 0.0 && r.stop > 0.0 { r.stop.min(r.trail) } else { r.stop.max(r.trail) };
        self.pos = Position { side, qty, entry: px, ts, i, best: px, trailed: false,
            stop: level(near, px * (1.0 - d * near)), target: level(r.target, px * (1.0 + d * r.target)) };
    }

    fn blocked(&self, ts: f64) -> bool {
        self.rules.no_trade.is_some_and(|(a, b, tz)| {
            let s = seconds_of_day(ts, tz);
            if a < b { s >= a && s < b } else { s >= a || s < b }
        })
    }

    fn halt(&mut self, i: usize, why: String) {
        self.note = format!("stopped at bar {}: {why}", count(i));
        self.finished = true;
    }

    fn full(&self) -> bool { self.rules.max_trades > 0 && self.trades.len() >= self.rules.max_trades }

    /// Bar `i` opens: yesterday's decision meets today's price.
    fn open(&mut self, i: usize) {
        let b = self.s.bars.clone();
        self.opened = i + 1;
        self.row = b.start(i);
        // Nobody trades through a hole: the order is off, and a position
        // leaves at the last price before it.
        if self.step > 0.0 && b.ts[i] - b.ts[i - 1] > self.rules.max_gap * self.step {
            self.pending = None;
            if self.pos.side != 0 {
                self.close(b.close[i - 1], i - 1, b.ts[i - 1], "gap");
                self.equity[i - 1] = self.realized;
            }
        }
        if self.full() && self.pos.side == 0 {
            return self.halt(i, format!("the max trades rule of {} was reached", count(self.rules.max_trades)));
        }
        let Some((side, mult, due)) = self.pending else { return };
        let (mut px, mut ts) = (b.open[i], b.ts[i]);
        if self.rules.latency > 0.0 {
            // The order is still on its way: it meets the first tick after it
            // lands, which may be in a later bar.
            if let Some(t) = &self.s.ticks {
                let end = if i + 1 < b.len() { b.start(i + 1) } else { t.len() };
                let k = self.row + t.ts[self.row..end].partition_point(|x| *x < due);
                if k == end { return }
                (px, ts, self.row) = (t.close[k], t.ts[k], k);
            } else if b.tf == TICK && ts < due { return }
        }
        self.pending = None;
        if side == self.pos.side { return }
        if self.pos.side != 0 { self.close(px, i, ts, "signal") }
        if side != 0 && !self.full() && !self.blocked(ts) { self.enter(px, i, ts, side, mult) }
    }

    /// Did the stop or the target go inside bar `i`, and at what price?
    fn hit(&self, i: usize) -> Option<(f64, f64, &'static str)> {
        let (b, p) = (&self.s.bars, &self.pos);
        let d = p.side as f64;
        let (worst, best) = if p.side > 0 { (b.low[i], b.high[i]) } else { (b.high[i], b.low[i]) };
        let stop = p.stop != 0.0 && d * worst <= d * p.stop;
        let target = p.target != 0.0 && d * best >= d * p.target;
        if !stop && !target { return None }
        let why = if p.trailed { "trailing stop" } else { "stop" };
        if let Some(t) = &self.s.ticks {
            // The ticks know which came first.  A stop is a market order, so
            // it gets the tick that set it off and not the level.
            let end = if i + 1 < b.len() { b.start(i + 1) } else { t.len() };
            return (self.row..end).find_map(|k| {
                let x = t.close[k];
                if p.stop != 0.0 && d * x <= d * p.stop { Some((x, t.ts[k], why)) }
                else if p.target != 0.0 && d * x >= d * p.target { Some((x, t.ts[k], "target")) }
                else { None }
            });
        }
        // Bars do not say which came first: assume the stop, because the
        // other way flatters.  A position carried into a bar that opened past
        // its level got out at that open.
        let (level, name) = if stop { (p.stop, why) } else { (p.target, "target") };
        let gap = p.i < i && if stop { d * b.open[i] < d * level } else { d * b.open[i] > d * level };
        Some((if gap { b.open[i] } else { level }, b.ts[i], name))
    }

    /// What the account would be worth if it got out at `px` now.
    fn mark(&self, px: f64, i: usize) -> f64 {
        let p = &self.pos;
        if p.side == 0 { return self.realized }
        let px = px - p.side as f64 * self.half(i, self.s.bars.open[i]);
        let gross = p.side as f64 * p.qty * (px - p.entry);
        self.realized + if self.rules.base_ccy && px != 0.0 { gross / px } else { gross }
    }

    /// Bar `i` is over: stops, the book, and then the strategy's turn.
    fn play(&mut self, i: usize) {
        let b = self.s.bars.clone();
        if self.pos.side != 0 && let Some((px, ts, why)) = self.hit(i) { self.close(px, i, ts, why) }
        if self.pos.side != 0 && self.rules.at_close { self.close(b.close[i], i, b.ts[i], "close") }
        if self.pos.side != 0 && self.rules.trail > 0.0 {
            // moved between bars, never inside one
            let p = &mut self.pos;
            let d = p.side as f64;
            p.best = if p.side > 0 { p.best.max(b.high[i]) } else { p.best.min(b.low[i]) };
            let stop = p.best * (1.0 - d * self.rules.trail);
            if d * stop > d * p.stop { p.stop = stop; p.trailed = true }
        }
        let eq = self.mark(b.close[i], i);
        self.equity.push(eq);
        self.peak = self.peak.max(eq);
        // A fixed size does not shrink with the account, so a losing run goes
        // through zero; no broker would let it go on from there.
        let dd = 100.0 * (self.peak - eq) / self.peak;
        let out = if eq <= 0.0 { Some(("wiped out", "the account was wiped out".to_owned())) }
            else if self.rules.max_dd > 0.0 && dd >= self.rules.max_dd {
                Some(("max drawdown", format!("the max drawdown rule of {}% was hit", g(self.rules.max_dd, 6))))
            } else { None };
        if let Some((why, note)) = out {
            if self.pos.side != 0 { self.close(b.close[i], i, b.ts[i], why) }
            self.equity[i] = self.realized;
            return self.halt(i, note);
        }
        if i < self.from { return }
        match self.signal.ask(i + 1, self.pos.side) {
            Err(e) => {
                self.note = format!("the strategy {e} at bar {} ({})", count(i), stamp(b.ts[i], Tz::UTC));
                self.finished = true;
            }
            Ok(None) => {}
            Ok(Some((side, mult))) => {
                let side = if self.rules.long_only { side.max(0) } else { side };
                // an order already on its way is not sent again
                if self.pending.is_none_or(|p| p.0 != side) {
                    self.pending = (side != self.pos.side).then_some((side, mult, b.ts[i] + b.tf + self.rules.latency));
                }
            }
        }
    }

    /// Trade up to a point: `opened` bars have begun and `closed` are over.
    /// Stops early when `go` says so.  Returns true if it got there.
    pub fn advance(&mut self, opened: usize, closed: usize, mut go: impl FnMut(usize) -> bool) -> bool {
        let n = self.s.bars.len();
        while !self.finished {
            let i = self.equity.len();              // the bar in hand
            if i >= n {
                if self.pos.side != 0 {
                    self.close(self.s.bars.close[n - 1], n - 1, self.s.bars.ts[n - 1], "end");
                    self.equity[n - 1] = self.realized;
                }
                self.finished = true;
                break;
            }
            if self.opened <= i {
                if i >= opened { return true }
                self.open(i);
                continue;
            }
            if i >= closed { return true }
            if !go(i) { return false }
            self.play(i);
        }
        true
    }

    /// The whole file, now.  `go(i)` is asked every bar whether to carry on.
    pub fn drain(&mut self, go: impl FnMut(usize) -> bool) {
        let n = self.s.bars.len();
        if !self.advance(n, n, go) { let i = self.equity.len(); self.halt(i, "cancelled".into()) }
    }

    /// Equity with the open position at this price.
    pub fn equity_at(&self, px: f64) -> f64 {
        self.mark(px, self.opened.min(self.s.bars.len()) - 1)
    }

    pub fn result(&self) -> Report {
        let b = &self.s.bars;
        let n = b.len();
        let mut equity = self.equity.clone();
        let mut note = self.note.clone();
        if self.finished { let last = if n < 2 { self.rules.capital } else { self.realized };
            if n < 2 || !note.starts_with("the strategy") { equity.resize(n, last) } else { let e = *equity.last().unwrap(); equity.resize(n, e) } }
        else {
            note = format!("forward test stopped at bar {} of {}", count(equity.len()), count(n));
            if self.pos.side != 0 {
                note += &format!("; still {} {} from {}, marked at the close", if self.pos.side > 0 { "long" } else { "short" },
                                 g(self.pos.qty, 6), g(self.pos.entry, 6));
            }
        }
        let k = equity.len();
        let mean = |v: &[f64]| if v.is_empty() { 0.0 } else { v.iter().sum::<f64>() / v.len() as f64 };
        let (spread, spread_from) = if self.rules.spread > 0.0 {
            (if self.rules.spread_pct { mean(&b.open) * self.rules.spread / 100.0 } else { self.rules.spread }, "the spread rule")
        } else { (self.s.spread.as_ref().map_or(0.0, |s| mean(s)), "the file's quotes") };
        Report { rules: self.rules.clone(), trades: self.trades.clone(), equity, bars: b.clone(), from: self.from.min(k.saturating_sub(1)),
                 note, spread, spread_from, market: String::new(), strategy: String::new(), seconds: 0.0, live: false }
    }
}

fn seconds_of_day(ts: f64, tz: Tz) -> u32 {
    crate::fmt::at(ts).map_or(0, |d| tz.from_utc_datetime(&d.naive_utc()).num_seconds_from_midnight())
}

fn median_gap(ts: &[f64]) -> f64 {
    let mut d: Vec<f64> = ts.windows(2).map(|w| w[1] - w[0]).collect();
    if d.is_empty() { return 0.0 }
    let m = d.len() / 2;
    let hi = *d.select_nth_unstable_by(m, f64::total_cmp).1;
    if d.len() % 2 == 1 { hi } else { (hi + d[..m].iter().copied().fold(f64::NEG_INFINITY, f64::max)) / 2.0 }
}

/// What a run produced.
pub struct Report {
    pub rules: Rules, pub trades: Vec<Trade>, pub equity: Vec<f64>, pub bars: Arc<Bars>,
    /// The bar trading began at: 0 for a backtest.
    pub from: usize,
    pub note: String, pub spread: f64, pub spread_from: &'static str,
    pub market: String, pub strategy: String, pub seconds: f64, pub live: bool,
}

#[derive(Debug, Default, Clone)]
pub struct Metrics {
    pub trades: usize, pub wins: usize, pub losses: usize, pub win_rate: f64, pub expected_value: f64,
    pub avg_win: f64, pub avg_loss: f64, pub best: f64, pub worst: f64, pub avg_bars: f64, pub profit_factor: f64, pub sqn: f64,
    pub net: f64, pub fees: f64, pub final_equity: f64, pub return_pct: f64, pub hold_pct: f64, pub cagr: f64, pub exposure: f64,
    pub sharpe: f64, pub sortino: f64, pub calmar: f64,
    pub win_hour: Option<(usize, f64)>, pub loss_hour: Option<(usize, f64)>,
    pub max_dd_pct: f64, pub max_dd: f64, pub dd_seconds: f64, pub dd_recovered: bool,
    pub win_streak: usize, pub loss_streak: usize,
}

/// (length, start) of the longest run of true.
fn longest(flags: impl Iterator<Item = bool>) -> (usize, usize) {
    let (mut best, mut run) = ((0, 0), 0);
    for (i, f) in flags.enumerate() {
        run = if f { run + 1 } else { 0 };
        if run > best.0 { best = (run, i + 1 - run) }
    }
    best
}

impl Report {
    pub fn metrics(&self) -> Metrics {
        let (t, eq, ts) = (&self.trades, &self.equity[self.from..], &self.bars.ts[self.from..self.equity.len()]);
        let capital = self.rules.capital;
        let n = t.len() as f64;
        let sum = |win: bool| t.iter().map(|t| t.pnl).filter(|p| if win { *p > 0.0 } else { *p < 0.0 }).fold((0usize, 0.0), |a, p| (a.0 + 1, a.1 + p));
        let ((wins, won), (losses, lost)) = (sum(true), sum(false));
        let per = |s: f64, k: usize| if k > 0 { s / k as f64 } else { 0.0 };
        let (avg_win, avg_loss, rate) = (per(won, wins), per(-lost, losses), per(wins as f64, t.len()));
        let last = eq.last().copied().unwrap_or(capital);
        let mut m = Metrics {
            trades: t.len(), wins, losses, win_rate: 100.0 * rate, expected_value: rate * avg_win - (1.0 - rate) * avg_loss, avg_win, avg_loss,
            best: t.iter().map(|t| t.pnl_pct).fold(f64::NAN, f64::max), worst: t.iter().map(|t| t.pnl_pct).fold(f64::NAN, f64::min),
            avg_bars: t.iter().map(|t| (t.exit_i - t.entry_i) as f64).sum::<f64>() / n,
            profit_factor: if lost < 0.0 { -won / lost } else { f64::NAN }, sqn: f64::NAN,
            net: t.iter().map(|t| t.pnl).sum(), fees: t.iter().map(|t| t.fee).sum(), final_equity: last,
            return_pct: 100.0 * (last - capital) / capital, hold_pct: f64::NAN, cagr: f64::NAN,
            sharpe: f64::NAN, sortino: f64::NAN, calmar: f64::NAN, dd_recovered: true, ..Metrics::default()
        };
        let sd = |v: &[f64], mean: f64| (v.iter().map(|x| (x - mean).powi(2)).sum::<f64>() / (v.len() as f64 - 1.0)).sqrt();
        if t.len() > 1 {
            let p: Vec<f64> = t.iter().map(|t| t.pnl).collect();
            let s = sd(&p, m.net / n);
            if s > 0.0 { m.sqn = n.sqrt() * (m.net / n) / s }
        }
        if !eq.is_empty() {
            let c = &self.bars.close[self.from..self.equity.len()];
            m.hold_pct = 100.0 * (c[c.len() - 1] / c[0] - 1.0);
            m.exposure = 100.0 * t.iter().map(|t| (t.exit_i - t.entry_i).max(1)).sum::<usize>() as f64 / eq.len() as f64;
            m.exposure = m.exposure.min(100.0);
            let years = (ts[ts.len() - 1] - ts[0]) / YEAR;
            // a rate of growth off a few days is a silly number
            if years > 0.08 && last > 0.0 { m.cagr = 100.0 * ((last / capital).powf(1.0 / years) - 1.0) }
        }
        // On the equity curve's own returns, by the bar spacing.  No
        // risk-free rate.
        let r: Vec<f64> = eq.windows(2).filter(|w| w[0] > 0.0).map(|w| (w[1] - w[0]) / w[0]).collect();
        let gap = median_gap(ts);
        if r.len() > 1 && gap > 0.0 {
            let mean = r.iter().sum::<f64>() / r.len() as f64;
            let (up, year) = (sd(&r, mean), (YEAR / gap).sqrt());
            let down = (r.iter().map(|x| x.min(0.0).powi(2)).sum::<f64>() / r.len() as f64).sqrt();
            if up > 0.0 { m.sharpe = mean / up * year }
            if down > 0.0 { m.sortino = mean / down * year }
        }
        let hour = |win: bool| {
            let mut c = [0usize; 24];
            for t in t.iter().filter(|t| if win { t.pnl > 0.0 } else { t.pnl < 0.0 }) { c[seconds_of_day(t.exit_ts, self.rules.zone) as usize / 3600] += 1 }
            let total: usize = c.iter().sum();
            let k = (0..24).rev().max_by_key(|&h| c[h]).unwrap();
            (total > 0).then(|| (k, 100.0 * c[k] as f64 / total as f64))
        };
        (m.win_hour, m.loss_hour) = (hour(true), hour(false));
        let mut peak = f64::NEG_INFINITY;
        let under: Vec<bool> = eq.iter().map(|&e| {
            peak = peak.max(e);
            if peak - e > m.max_dd { m.max_dd = peak - e; m.max_dd_pct = if peak > 0.0 { 100.0 * m.max_dd / peak } else { 0.0 } }
            e < peak
        }).collect();
        let (len, at) = longest(under.into_iter());
        if len > 0 {
            m.dd_seconds = ts[(at + len).min(ts.len() - 1)] - ts[at.saturating_sub(1)];
            m.dd_recovered = at + len < eq.len();
        }
        if m.max_dd_pct > 0.0 { m.calmar = m.cagr / m.max_dd_pct }
        m.win_streak = longest(t.iter().map(|t| t.pnl > 0.0)).0;
        m.loss_streak = longest(t.iter().map(|t| t.pnl < 0.0)).0;
        m
    }

    /// (label, text) in the order a person wants to read them.
    pub fn rows(&self) -> Vec<(&'static str, String)> {
        let (m, r) = (self.metrics(), &self.rules);
        let or = |x: f64, f: String| if x.is_finite() { f } else { "--".to_owned() };
        let ratio = |x: f64| or(x, format!("{x:.2}"));
        let hour = |h: Option<(usize, f64)>, what| h.map_or(format!("no {what} trades"), |(h, s)| format!("{h:02}:00-{h:02}:59 {}  ({s:.0}% of them)", r.zone));
        let mut costs = vec![];
        if self.spread > 0.0 { costs.push(format!("spread {} from {}", g(self.spread, 6), self.spread_from)) }
        if r.commission > 0.0 { costs.push(format!("commission {}% a side", g(r.commission * 100.0, 6))) }
        if r.slippage > 0.0 { costs.push(format!("slippage {}% a side", g(r.slippage * 100.0, 6))) }
        if r.latency > 0.0 && (self.bars.tf == TICK || self.bars.starts.is_some()) { costs.push(format!("latency {} ms", g(r.latency * 1000.0, 6))) }
        // A backtest that charges nothing is the easiest way to believe in an
        // edge that is not there, so say so.
        let costs = if costs.is_empty() { "NONE: filled at the mid".into() } else { costs.join(", ") };
        vec![
            ("Net profit", format!("{}   ({:+.2}%)", commas(m.net, 2), m.return_pct)),
            ("Buy and hold", or(m.hold_pct, format!("{:+.2}%", m.hold_pct))),
            ("Growth a year", or(m.cagr, format!("{:+.2}%", m.cagr))),
            ("Final equity", commas(m.final_equity, 2)),
            ("Costs charged", costs),
            ("Fees paid", commas(m.fees, 2)),
            ("Trades", format!("{}   ({} won, {} lost)", count(m.trades), count(m.wins), count(m.losses))),
            ("Win rate", format!("{:.1}%", m.win_rate)),
            ("Expected value", format!("{} per trade", commas(m.expected_value, 2))),
            ("Average win", commas(m.avg_win, 2)),
            ("Average loss", commas(m.avg_loss, 2)),
            ("Best / worst trade", or(m.best, format!("{:+.2}% / {:+.2}%", m.best, m.worst))),
            ("Average holding", or(m.avg_bars, format!("{:.1} bars", m.avg_bars))),
            ("Time in the market", format!("{:.1}%", m.exposure)),
            ("Profit factor", ratio(m.profit_factor)),
            ("System quality (SQN)", ratio(m.sqn)),
            ("Sharpe ratio", or(m.sharpe, format!("{:.2}  annualised", m.sharpe))),
            ("Sortino ratio", or(m.sortino, format!("{:.2}  annualised", m.sortino))),
            ("Calmar ratio", ratio(m.calmar)),
            ("Max drawdown", format!("{:.2}%   ({})", m.max_dd_pct, commas(m.max_dd, 2))),
            ("Drawdown duration", format!("{}{}", span(m.dd_seconds), if m.dd_seconds > 0.0 && !m.dd_recovered { "  (never recovered)" } else { "" })),
            ("Winning trade period", hour(m.win_hour, "winning")),
            ("Losing trade period", hour(m.loss_hour, "losing")),
            ("Winning streak", format!("{} trades", count(m.win_streak))),
            ("Losing streak", format!("{} trades", count(m.loss_streak))),
        ]
    }

    /// The trade log.  The header names the zone when it is not UTC.
    pub fn write_trades(&self, w: &mut impl Write) -> io::Result<()> {
        let z = self.rules.zone;
        let mark = if z == Tz::UTC { String::new() } else { format!(" ({z})") };
        writeln!(w, "no,side,entry_time{mark},exit_time{mark},entry,exit,quantity,pnl,pnl_pct,fee,bars_held,exit_reason,equity_after")?;
        for (k, t) in self.trades.iter().enumerate() {
            writeln!(w, "{},{},{},{},{},{},{},{},{},{},{},{},{}", k + 1, if t.long { "long" } else { "short" }, stamp(t.entry_ts, z), stamp(t.exit_ts, z),
                g(t.entry, 10), g(t.exit, 10), g(t.qty, 10), g(t.pnl, 10), g(t.pnl_pct, 6), g(t.fee, 10), t.exit_i - t.entry_i, t.reason, g(t.equity, 10))?;
        }
        Ok(())
    }

    pub fn write_equity(&self, w: &mut impl Write) -> io::Result<()> {
        let z = self.rules.zone;
        writeln!(w, "time{},equity", if z == Tz::UTC { String::new() } else { format!(" ({z})") })?;
        for (t, e) in self.bars.ts.iter().zip(&self.equity) { writeln!(w, "{},{}", stamp(*t, z), g(*e, 10))? }
        Ok(())
    }
}
