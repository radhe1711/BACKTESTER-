//! The replay: one cursor per market over its mapped columns, and one clock.
//!
//! The clock runs on real time.  At 1x a five-minute candle takes five
//! minutes to form and a tick arrives as long after the one before it as it
//! did in the market.  Only a shut market is skipped.

use std::path::{Path, PathBuf};
use std::sync::Arc;

use rayon::prelude::*;

use crate::loader::{Col, Kind, Mapped, Progress, Res, mapped};

/// Seconds in a bar.  Zero is no bar at all: every tick by itself.
pub const TICK: f64 = 0.0;

/// A series of bars.  A tick series is one too, each tick its own bar with
/// the price as all four of its corners, so charts, indicators and the
/// tester need no second case.
#[derive(Clone)]
pub struct Bars {
    pub ts: Col, pub open: Col, pub high: Col, pub low: Col, pub close: Col,
    pub vol: Option<Col>,
    /// The file row each bar starts on; None when every row is a bar.
    pub starts: Option<Col>,
    pub tf: f64,
}

impl Bars {
    pub fn len(&self) -> usize { self.ts.len() }
    pub fn is_empty(&self) -> bool { self.ts.is_empty() }
    pub fn start(&self, k: usize) -> usize { self.starts.as_ref().map_or(k, |s| s[k] as usize) }
}

/// First index in `v[from..]` holding more than `x`, near `from` first: a
/// search of the whole column reads pages from all over the file.
fn after(v: &[f64], from: usize, x: f64) -> usize {
    let mut step = 64;
    let mut lo = from;
    while lo + step < v.len() && v[lo + step] <= x { lo += step; step *= 2; }
    let hi = (lo + step + 1).min(v.len());
    lo + v[lo..hi].partition_point(|t| *t <= x)
}

/// Add bars up into bars of `tf` seconds, on every core.  Each core starts on
/// a bar's first row, so the pieces join without a seam.
pub fn aggregate(b: &Bars, tf: f64) -> Bars {
    let n = b.len();
    let (ts, open, high, low, close) = (&b.ts[..], &b.open[..], &b.high[..], &b.low[..], &b.close[..]);
    let bucket = |i: usize| (ts[i] / tf).floor();
    let parts = (n >> 16).clamp(1, rayon::current_num_threads());
    let mut cuts: Vec<usize> = (0..parts).map(|p| {
        let i = n * p / parts;
        if i == 0 { 0 } else { let e = bucket(i - 1); i + ts[i..].partition_point(|t| (t / tf).floor() <= e) }
    }).collect();
    cuts.push(n);
    let done: Vec<[Vec<f64>; 7]> = cuts.par_windows(2).map(|w| {
        let mut out: [Vec<f64>; 7] = Default::default();
        let mut i = w[0];
        while i < w[1] {
            let (s, k) = (i, bucket(i));
            let (mut h, mut l, mut v) = (f64::NAN, f64::NAN, 0.0);
            while i < w[1] && bucket(i) == k {
                h = h.max(high[i]);
                l = l.min(low[i]);
                v += b.vol.as_ref().map_or(0.0, |v| if v[i].is_nan() { 0.0 } else { v[i] });
                i += 1;
            }
            let bar = [k * tf, open[s], h, l, close[i - 1], v, b.start(s) as f64];
            for (o, x) in out.iter_mut().zip(bar) { o.push(x) }
        }
        out
    }).collect();
    let mut c = (0..7).map(|k| Col::from(done.iter().flat_map(|d| d[k].iter().copied()).collect::<Vec<f64>>()));
    let mut next = || c.next().unwrap();
    Bars { ts: next(), open: next(), high: next(), low: next(), close: next(), vol: Some(next()), starts: Some(next()), tf }
}

/// The price of a candle part of the way through forming.
///
/// A bar file says where a candle opened, turned and closed but not when, so
/// the way between is drawn: open, the nearer end first, the other end, then
/// the close, at an even pace.  Nothing trades on it.
#[derive(Clone, Copy, Debug, PartialEq)]
pub struct Forming { pub open: f64, pub high: f64, pub low: f64, pub close: f64 }

pub fn forming(o: f64, h: f64, l: f64, c: f64, part: f64) -> Forming {
    let path = if c >= o { [o, l, h, c] } else { [o, h, l, c] };
    let total: f64 = path.windows(2).map(|w| (w[1] - w[0]).abs()).sum();
    if part >= 1.0 || !total.is_finite() { return Forming { open: o, high: h, low: l, close: c } }
    let mut left = total * part.max(0.0);
    let mut f = Forming { open: o, high: o, low: o, close: o };
    for w in path.windows(2) {
        let leg = (w[1] - w[0]).abs();
        let p = if left >= leg { w[1] } else { w[0] + (w[1] - w[0]).signum() * left };
        f.high = f.high.max(p);
        f.low = f.low.min(p);
        f.close = p;
        if left < leg { break }
        left -= leg;
    }
    f
}

/// One market.
pub struct Feed {
    pub path: PathBuf, pub name: String, pub kind: Kind,
    /// The file exactly as it is: its own timeframe, or its ticks.
    pub native: Bars,
    base: Option<Bars>,
    pub bid: Option<Col>, pub ask: Option<Col>,
    /// Rows the replay has reached.  On a bar file the last may still be forming.
    pub i: usize,
    /// This market's own clock; None before the first Play.
    pub t: Option<f64>,
    /// A hole longer than this is the market being shut.
    pub shut: f64,
    day: (f64, usize, f64),
}

/// The usual spacing of a file's rows, from the first of them.
fn native_tf(ts: &[f64]) -> f64 {
    let mut d: Vec<f64> = ts.windows(2).take(5000).map(|w| w[1] - w[0]).filter(|d| *d > 0.0).collect();
    if d.is_empty() { return 60.0 }
    let m = d.len() / 2;
    *d.select_nth_unstable_by(m, f64::total_cmp).1
}

impl Feed {
    pub fn open(path: &Path, progress: Progress) -> Res<Feed> {
        Self::from_mapped(path, mapped(path, progress)?)
    }

    fn from_mapped(path: &Path, m: Mapped) -> Res<Feed> {
        let ts = m.get("ts").unwrap();
        let four = |p: &str| -> Res<[Col; 4]> {
            let g = |k: &str| m.get(&format!("{p}{k}")).ok_or_else(|| format!("the cache of this file has no {k} column"));
            Ok([g("open")?, g("high")?, g("low")?, g("close")?])
        };
        let (tf, [open, high, low, close]) = match m.kind {
            Kind::Tick => { let p = m.get("price").unwrap(); (TICK, [p.clone(), p.clone(), p.clone(), p]) }
            Kind::Ohlc => (native_tf(&ts), four("")?),
        };
        let base = if m.kind == Kind::Tick && m.base_rows > 0 {
            let [open, high, low, close] = four("base_")?;
            Some(Bars { ts: m.get("base_ts").ok_or("the cache of this file has no base_ts column")?, open, high, low, close,
                        vol: m.get("base_vol"), starts: m.get("base_i"), tf: crate::loader::BASE_TF })
        } else { None };
        // A quiet market is sat through and a shut one is not.  For ticks that
        // is ten minutes of silence, more in a market that trades rarely; for
        // bars it is an hour with no bar, or 20 bars when those are shorter.
        let shut = if m.kind == Kind::Tick {
            (20.0 * native_tf(&ts)).max(600.0)
        } else { (20.0 * tf).min(tf.max(3600.0)) };
        Ok(Feed {
            path: path.to_owned(), name: m.name.clone(), kind: m.kind,
            native: Bars { ts, open, high, low, close, vol: m.get("vol"), starts: None, tf },
            base, bid: m.get("bid"), ask: m.get("ask"), i: 0, t: None, shut, day: (f64::NAN, 0, f64::NAN),
        })
    }

    pub fn rows(&self) -> usize { self.native.len() }

    /// The timeframes this market can be shown at, its own first.
    pub fn timeframes(&self) -> Vec<f64> {
        std::iter::once(self.native.tf).chain(TIMEFRAMES.iter().map(|t| t.1).filter(|t| {
            *t > self.native.tf && (self.kind == Kind::Tick || (t / self.native.tf).fract() == 0.0)
        })).collect()
    }

    /// What `bars` needs, detached from the feed so a worker can do it.
    pub fn maker(&self, tf: f64) -> impl FnOnce() -> Arc<Bars> + Send + 'static {
        let (native, base) = (self.native.clone(), self.base.clone());
        move || Arc::new(match base {
            _ if tf == native.tf => native,
            Some(b) if tf == b.tf => b,
            Some(b) if tf > b.tf && (tf / b.tf).fract() == 0.0 => aggregate(&b, tf),
            _ => aggregate(&native, tf),
        })
    }

    pub fn bars(&self, tf: f64) -> Arc<Bars> { self.maker(tf)() }

    /// Ask minus bid at each bar's first tick.  The replayed price is the mid,
    /// which nobody ever traded at, so the tester charges this on top.
    pub fn spread(&self, b: &Bars) -> Option<Vec<f64>> {
        let (bid, ask) = (self.bid.as_ref()?, self.ask.as_ref()?);
        if self.kind != Kind::Tick { return None }
        Some((0..b.len()).into_par_iter().map(|k| {
            let s = ask[b.start(k)] - bid[b.start(k)];
            if s.is_finite() && s > 0.0 { s } else { 0.0 }
        }).collect())
    }

    // -- the clock --------------------------------------------------------

    /// When the newest row stops changing: a tick at once, a bar at its end.
    fn busy(&self) -> f64 {
        if self.i == 0 { return f64::NEG_INFINITY }
        self.native.ts[self.i - 1] + self.native.tf
    }

    fn next(&self) -> Option<f64> { self.native.ts.get(self.i).copied() }

    pub fn done(&self) -> bool { self.i >= self.rows() && self.t.is_some_and(|t| t >= self.busy()) }

    fn set(&mut self, t: f64) -> usize {
        let from = self.i;
        self.i = after(&self.native.ts, self.i, t);
        self.t = Some(t);
        self.i - from
    }

    /// How much of the newest row has happened, 0 to 1.
    pub fn part(&self) -> f64 {
        if self.i == 0 || self.native.tf == TICK { return 1.0 }
        // a bar the next one has overtaken is over, whatever its length
        ((self.t.unwrap_or(f64::INFINITY) - self.native.ts[self.i - 1]) / self.native.tf).clamp(0.0, 1.0)
    }

    /// Let `dt` seconds of market time pass.  Returns the rows that arrived.
    pub fn advance(&mut self, dt: f64) -> usize {
        let Some(next) = self.next() else {
            if let Some(t) = self.t { self.t = Some((t + dt).min(self.busy().max(t))) }
            return 0;
        };
        let t = self.t.map_or(next, |t| t + dt);
        let jump = t < next && t >= self.busy() && next - self.busy() > self.shut;
        self.set(if jump { next } else { t })
    }

    /// Exactly one more row, whole.
    fn step(&mut self) -> usize {
        // a bar half formed is finished first
        if self.i > 0 && self.part() < 1.0 { self.t = Some(self.busy()); return 0 }
        if self.i >= self.rows() { return 0 }
        self.i += 1;
        self.t = Some(self.busy());
        1
    }

    pub fn reset(&mut self) { self.i = 0; self.t = None; }

    // -- reading ------------------------------------------------------------

    /// The newest row as it stands now.
    pub fn last(&self) -> Option<Forming> {
        let k = self.i.checked_sub(1)?;
        let b = &self.native;
        Some(forming(b.open[k], b.high[k], b.low[k], b.close[k], self.part()))
    }

    pub fn last_ts(&self) -> Option<f64> { Some(self.native.ts[self.i.checked_sub(1)?]) }

    pub fn price(&self) -> f64 { self.last().map_or(f64::NAN, |l| l.close) }

    /// The price now, or this one before there is any.
    pub fn price_or(&self, x: f64) -> f64 { let p = self.price(); if p.is_finite() { p } else { x } }

    pub fn quote(&self, side: &Option<Col>) -> f64 {
        match (side, self.i) { (Some(c), i) if i > 0 => c[i - 1], _ => f64::NAN }
    }

    /// Percent against the previous day's close, the way a broker shows it.
    pub fn day_change(&mut self) -> f64 {
        let (Some(ts), px) = (self.last_ts(), self.price()) else { return f64::NAN };
        let day = (ts / 86400.0).floor() * 86400.0;
        if day != self.day.0 {
            let from = if day > self.day.0 { self.day.1.min(self.i) } else { 0 };
            let j = from + self.native.ts[from..self.i].partition_point(|t| *t < day);
            self.day = (day, j, if j > 0 { self.native.close[j - 1] } else { self.native.open[0] });
        }
        if self.day.2 != 0.0 { (px / self.day.2 - 1.0) * 100.0 } else { f64::NAN }
    }

    /// How many of these bars the replay has reached, the newest perhaps
    /// still forming.
    pub fn reached(&self, b: &Bars) -> usize {
        match &b.starts { None => self.i, Some(s) => s.partition_point(|x| *x < self.i as f64) }
    }

    /// How many are over, and so may be traded on.  A tick is over when it
    /// arrives; a candle when its time is up or the next has begun.
    pub fn closed(&self, b: &Bars) -> usize {
        let n = self.reached(b);
        if n == 0 { return 0 }
        let over = self.part() >= 1.0 && (b.starts.is_none() || self.i >= self.rows());
        if over { n } else { n - 1 }
    }
}

/// The newest bar of a chart whose bars hold many rows, kept up row by row:
/// adding a day of ticks up again every frame would cost more than the frame.
#[derive(Default)]
pub struct Partial { bar: usize, upto: usize, high: f64, low: f64, vol: f64 }

impl Partial {
    /// (open, high, low, close, volume) of the bar the replay is in.
    pub fn read(&mut self, f: &Feed, b: &Bars) -> Option<(Forming, f64)> {
        let k = f.reached(b).checked_sub(1)?;
        let (start, last, n) = (b.start(k), f.i - 1, &f.native);
        if self.bar != k + 1 || self.upto > last {
            *self = Partial { bar: k + 1, upto: start, high: f64::NAN, low: f64::NAN, vol: 0.0 };
        }
        for i in self.upto..last {                       // whole rows
            self.high = self.high.max(n.high[i]);
            self.low = self.low.min(n.low[i]);
            self.vol += n.vol.as_ref().map_or(0.0, |v| if v[i].is_nan() { 0.0 } else { v[i] });
        }
        self.upto = last;
        let now = f.last()?;                             // the newest, as far as it is
        let vol = self.vol + n.vol.as_ref().map_or(0.0, |v| if v[last].is_nan() { 0.0 } else { v[last] * f.part() });
        Some((Forming { open: n.open[start], high: self.high.max(now.high), low: self.low.min(now.low), close: now.close }, vol))
    }
}

/// Paces the feeds.  Independent: each market plays from its own start, so
/// files of different years replay side by side.  Synced: one instant for
/// all, and a market whose file starts later stays shut until then.
pub struct Clock { pub speed: f64, pub synced: bool, pub t: Option<f64>, pub events: u64 }

impl Default for Clock { fn default() -> Self { Clock { speed: 1.0, synced: false, t: None, events: 0 } } }

impl Clock {
    /// A feed opened during a synced replay joins at the present instant.
    pub fn join(&self, f: &mut Feed) {
        if let (true, Some(t)) = (self.synced, self.t) { f.set(t); }
    }

    pub fn restart(&mut self, feeds: &mut [Feed]) {
        for f in feeds { f.reset() }
        self.t = None;
        self.events = 0;
    }

    pub fn tick(&mut self, feeds: &mut [Feed], real: f64) -> usize {
        let dt = real.max(0.0) * self.speed;
        let n = if !self.synced {
            let n = feeds.iter_mut().map(|f| f.advance(dt)).sum();
            self.t = feeds.iter().filter_map(|f| f.t).reduce(f64::max);
            n
        } else {
            let least = |a: f64, b: f64| a.min(b);
            let next = feeds.iter().filter_map(Feed::next).reduce(least);
            let busy = feeds.iter().map(Feed::busy).fold(f64::NEG_INFINITY, f64::max);
            let shut = feeds.iter().map(|f| f.shut).fold(0.0, f64::max);
            let t = match (self.t, next) {
                (None, None) => return 0,
                (None, Some(n)) => n,
                (Some(t), Some(n)) if t + dt < n && t + dt >= busy && n - busy > shut => n,
                (Some(t), Some(_)) => t + dt,
                (Some(t), None) => (t + dt).min(busy.max(t)),
            };
            self.t = Some(t);
            feeds.iter_mut().map(|f| f.set(t)).sum()
        };
        self.events += n as u64;
        n
    }

    /// One more row for each market; when synced, for whichever is next.
    pub fn step(&mut self, feeds: &mut [Feed]) {
        let n: usize = if !self.synced {
            let n = feeds.iter_mut().map(Feed::step).sum();
            self.t = feeds.iter().filter_map(|f| f.t).reduce(f64::max);
            n
        } else {
            let Some(next) = feeds.iter().filter_map(Feed::next).reduce(f64::min) else { return };
            self.t = Some(next);
            feeds.iter_mut().map(|f| f.set(next)).sum()
        };
        self.events += n as u64;
    }
}

pub const TIMEFRAMES: [(&str, f64); 12] = [("1s", 1.0), ("5s", 5.0), ("15s", 15.0), ("30s", 30.0), ("1m", 60.0),
    ("5m", 300.0), ("15m", 900.0), ("30m", 1800.0), ("1h", 3600.0), ("4h", 14400.0), ("1d", 86400.0), ("1w", 604800.0)];

pub fn tf_name(tf: f64) -> String {
    if tf == TICK { return "Tick".into() }
    TIMEFRAMES.iter().find(|t| t.1 == tf).map(|t| t.0.to_owned()).unwrap_or_else(|| {
        if tf % 3600.0 == 0.0 { format!("{}h", tf / 3600.0) } else if tf % 60.0 == 0.0 { format!("{}m", tf / 60.0) } else { format!("{tf}s") }
    })
}
