//! Indicators over a window of bars.
//!
//! Each reads the bars it is given and returns one line or more of the same
//! length, NaN where it is not defined yet.  `from` is the first bar anybody
//! will look at: a rolling figure is worked out from there on and no earlier,
//! so the cost follows the screen and not the run-up.

pub struct Window { pub open: Vec<f64>, pub high: Vec<f64>, pub low: Vec<f64>, pub close: Vec<f64>, pub vol: Vec<f64> }

pub type Line = (String, Vec<f64>);

/// Bars of run-up a period needs before its answer is the full-history one.
/// Sized for MACD, whose slow average spans 2n+2 and is then smoothed again.
pub fn warmup(n: usize) -> usize { (15 * n).max(150) }

pub const PERIOD_MAX: usize = 5000;

/// (name, has a pane of its own, usual period)
pub const LIST: &[(&str, bool, usize)] = &[
    ("SMA", false, 20), ("EMA", false, 20), ("WMA", false, 20), ("Bollinger Bands", false, 20), ("Donchian Channel", false, 20),
    ("Keltner Channel", false, 20), ("VWAP", false, 20),
    ("RSI", true, 14), ("MACD", true, 12), ("Stochastic", true, 14), ("Williams %R", true, 14), ("CCI", true, 20), ("ATR", true, 14),
    ("ADX", true, 14), ("Momentum", true, 10), ("Std Dev", true, 20), ("OBV", true, 20), ("MFI", true, 14),
    ("Rate of Change %", true, 14), ("Rate of Return (log) %", true, 14),
    ("Z-Score", true, 20), ("Linear Regression Slope", true, 20), ("Linear Regression R2", true, 20), ("Realized Volatility %", true, 20),
    ("Sharpe Ratio", true, 60), ("Return Skew", true, 60), ("Return Kurtosis", true, 60), ("Return Autocorrelation", true, 60),
    ("Hurst Exponent", true, 100), ("Drawdown %", true, 60), ("Efficiency Ratio", true, 20), ("Percentile Rank", true, 60),
];

pub fn own_pane(name: &str) -> bool { LIST.iter().any(|l| l.0 == name && l.1) }

const ANNUAL: f64 = 252.0;

/// `f` over each full window of `n`, from `from` on; NaN if any of it is.
fn roll(x: &[f64], n: usize, from: usize, f: impl Fn(&[f64]) -> f64) -> Vec<f64> {
    let mut out = vec![f64::NAN; x.len()];
    for i in from.max(n - 1)..x.len() {
        let w = &x[i + 1 - n..=i];
        if !w.iter().any(|v| v.is_nan()) { out[i] = f(w) }
    }
    out
}

fn sum(w: &[f64]) -> f64 { w.iter().sum() }
fn mean(w: &[f64]) -> f64 { sum(w) / w.len() as f64 }
fn dev(w: &[f64]) -> f64 { let m = mean(w); (w.iter().map(|x| (x - m).powi(2)).sum::<f64>() / w.len() as f64).sqrt() }
fn top(w: &[f64]) -> f64 { w.iter().copied().fold(f64::NEG_INFINITY, f64::max) }
fn low(w: &[f64]) -> f64 { w.iter().copied().fold(f64::INFINITY, f64::min) }
/// Nothing divides by zero here; the line just has a gap.
fn nz(x: f64) -> f64 { if x == 0.0 { f64::NAN } else { x } }

fn ewm(x: &[f64], alpha: f64) -> Vec<f64> {
    let (mut avg, mut old) = (f64::NAN, 1.0);
    x.iter().map(|&v| {
        if avg.is_nan() { avg = v }
        else {
            old *= 1.0 - alpha;
            if !v.is_nan() { avg = (old * avg + alpha * v) / (old + alpha); old = 1.0 }
        }
        avg
    }).collect()
}
fn ema(x: &[f64], span: usize) -> Vec<f64> { ewm(x, 2.0 / (span as f64 + 1.0)) }

fn zip(a: &[f64], b: &[f64], f: impl Fn(f64, f64) -> f64) -> Vec<f64> { a.iter().zip(b).map(|(a, b)| f(*a, *b)).collect() }

/// `f(now, k bars ago)`
fn lag(x: &[f64], k: usize, f: impl Fn(f64, f64) -> f64) -> Vec<f64> {
    (0..x.len()).map(|i| if i < k { f64::NAN } else { f(x[i], x[i - k]) }).collect()
}

fn true_range(b: &Window) -> Vec<f64> {
    (0..b.close.len()).map(|i| {
        let r = b.high[i] - b.low[i];
        if i == 0 { return r }
        let c = b.close[i - 1];
        r.max((b.high[i] - c).abs()).max((b.low[i] - c).abs())
    }).collect()
}

/// Least-squares (slope, R squared) of a window against 0, 1, 2...
fn line(w: &[f64]) -> (f64, f64) {
    let (n, my) = (w.len() as f64, mean(w));
    let mx = (n - 1.0) / 2.0;
    let (mut xy, mut xx, mut yy) = (0.0, 0.0, 0.0);
    for (i, y) in w.iter().enumerate() {
        let (dx, dy) = (i as f64 - mx, y - my);
        xy += dx * dy;
        xx += dx * dx;
        yy += dy * dy;
    }
    (xy / nz(xx), xy * xy / nz(xx * yy))
}

fn shape(w: &[f64], power: i32) -> (f64, f64) {
    let m = mean(w);
    (w.iter().map(|x| (x - m).powi(2)).sum(), w.iter().map(|x| (x - m).powi(power)).sum())
}

/// One indicator's lines, or none if the name is unknown.
pub fn compute(name: &str, b: &Window, n: usize, from: usize) -> Vec<Line> {
    let n = n.clamp(1, PERIOD_MAX);
    let (c, k) = (&b.close, n as f64);
    let early = from.saturating_sub(n);           // for a rolling of a rolling
    let one = |label: &str, v: Vec<f64>| vec![(format!("{label} {n}"), v)];
    let typical = || (0..c.len()).map(|i| (b.high[i] + b.low[i] + c[i]) / 3.0).collect::<Vec<_>>();
    let vol = || b.vol.iter().map(|v| if v.is_nan() { 0.0 } else { *v }).collect::<Vec<_>>();
    let highs = || roll(&b.high, n, from, top);
    let lows = || roll(&b.low, n, from, low);
    let band = |mid: Vec<f64>, off: Vec<f64>, l: &str| vec![
        (format!("{l} mid {n}"), mid.clone()), (format!("{l} up {n}"), zip(&mid, &off, |m, o| m + 2.0 * o)),
        (format!("{l} low {n}"), zip(&mid, &off, |m, o| m - 2.0 * o))];
    let wilder = |x: &[f64]| ewm(x, 1.0 / k);
    match name {
        "SMA" => one("SMA", roll(c, n, from, mean)),
        "EMA" => one("EMA", ema(c, n)),
        "WMA" => one("WMA", roll(c, n, from, |w| w.iter().enumerate().map(|(i, x)| x * (i + 1) as f64).sum::<f64>() / (k * (k + 1.0) / 2.0))),
        "Bollinger Bands" => band(roll(c, n, from, mean), roll(c, n, from, dev), "BB"),
        "Donchian Channel" => {
            let (h, l) = (highs(), lows());
            let mid = zip(&h, &l, |h, l| (h + l) / 2.0);
            vec![(format!("DC up {n}"), h), (format!("DC low {n}"), l), (format!("DC mid {n}"), mid)]
        }
        "Keltner Channel" => band(ema(c, n), ema(&true_range(b), n), "KC"),
        // over n bars, not the session: the data has no session breaks in it
        "VWAP" => { let v = vol(); one("VWAP", zip(&roll(&zip(&typical(), &v, |t, v| t * v), n, from, sum), &roll(&v, n, from, sum), |a, v| a / nz(v))) }
        "RSI" => {
            let d = lag(c, 1, |a, b| a - b);
            let up = wilder(&d.iter().map(|d| if d.is_nan() { *d } else { d.max(0.0) }).collect::<Vec<_>>());
            let dn = wilder(&d.iter().map(|d| if d.is_nan() { *d } else { (-d).max(0.0) }).collect::<Vec<_>>());
            one("RSI", zip(&up, &dn, |u, d| 100.0 - 100.0 / (1.0 + u / nz(d))))
        }
        "MACD" => {
            let l = zip(&ema(c, n), &ema(c, 2 * n + 2), |a, b| a - b);
            let s = ema(&l, 9);
            let h = zip(&l, &s, |a, b| a - b);
            vec![("MACD".into(), l), ("Signal".into(), s), ("Hist".into(), h)]
        }
        "Stochastic" => {
            let (h, l) = (roll(&b.high, n, from.saturating_sub(3), top), roll(&b.low, n, from.saturating_sub(3), low));
            let v: Vec<f64> = (0..c.len()).map(|i| 100.0 * (c[i] - l[i]) / nz(h[i] - l[i])).collect();
            let d = roll(&v, 3, from, mean);
            vec![(format!("%K {n}"), v), ("%D".into(), d)]
        }
        "Williams %R" => { let (h, l) = (highs(), lows()); one("%R", (0..c.len()).map(|i| -100.0 * (h[i] - c[i]) / nz(h[i] - l[i])).collect()) }
        "CCI" => {
            let off = zip(&{ typical() }, &roll(&typical(), n, early, mean), |t, m| t - m);
            let md = roll(&off.iter().map(|x| x.abs()).collect::<Vec<_>>(), n, from, mean);
            one("CCI", zip(&off, &md, |o, m| o / (0.015 * nz(m))))
        }
        "ATR" => one("ATR", wilder(&true_range(b))),
        "ADX" => {
            let (up, dn) = (lag(&b.high, 1, |a, b| a - b), lag(&b.low, 1, |a, b| b - a));
            let atr = wilder(&true_range(b));
            let di = |a: &[f64], b: &[f64]| zip(&wilder(&zip(a, b, |a, b| if a > b && a > 0.0 { a } else { 0.0 })), &atr, |x, t| 100.0 * x / nz(t));
            let (p, m) = (di(&up, &dn), di(&dn, &up));
            let adx = wilder(&zip(&p, &m, |p, m| 100.0 * (p - m).abs() / nz(p + m)));
            vec![(format!("ADX {n}"), adx), ("+DI".into(), p), ("-DI".into(), m)]
        }
        "Momentum" => one("MOM", lag(c, n, |a, b| a - b)),
        "Std Dev" => one("STDDEV", roll(c, n, from, dev)),
        "OBV" => {
            let v = vol();
            let signed: Vec<f64> = (0..c.len()).map(|i| if i == 0 || c[i] == c[i - 1] { 0.0 } else { v[i] * (c[i] - c[i - 1]).signum() }).collect();
            one("OBV", roll(&signed, n, from, sum))
        }
        "MFI" => {
            let (t, v) = (typical(), vol());
            let side = |s: f64| roll(&(0..t.len()).map(|i| if i > 0 && s * (t[i] - t[i - 1]) > 0.0 { t[i] * v[i] } else { 0.0 }).collect::<Vec<_>>(), n, from, sum);
            one("MFI", zip(&side(1.0), &side(-1.0), |p, m| 100.0 - 100.0 / (1.0 + p / nz(m))))
        }
        "Rate of Change %" => one("ROC", lag(c, n, |a, b| 100.0 * (a / nz(b) - 1.0))),
        "Rate of Return (log) %" => one("LOGRET", lag(c, n, |a, b| 100.0 * (a / b).ln())),
        "Z-Score" => one("Z", roll(c, n, from, |w| (w[n - 1] - mean(w)) / nz(dev(w)))),
        "Linear Regression Slope" => one("LRS", roll(c, n, from, |w| line(w).0)),
        "Linear Regression R2" => one("R2", roll(c, n, from, |w| line(w).1)),
        "Realized Volatility %" => one("RV", roll(&lag(c, 1, |a, b| (a / b).ln()), n, from, |w| dev(w) * ANNUAL.sqrt() * 100.0)),
        "Sharpe Ratio" => one("SHARPE", roll(&lag(c, 1, |a, b| (a / b).ln()), n, from, |w| mean(w) / nz(dev(w)) * ANNUAL.sqrt())),
        "Return Skew" => one("SKEW", roll(&lag(c, 1, |a, b| a / b - 1.0), n, from, |w| {
            let (m2, m3) = shape(w, 3);
            if n < 3 { f64::NAN } else { k * (k - 1.0).sqrt() / (k - 2.0) * m3 / nz(m2).powf(1.5) }
        })),
        "Return Kurtosis" => one("KURT", roll(&lag(c, 1, |a, b| a / b - 1.0), n, from, |w| {
            let (m2, m4) = shape(w, 4);
            if n < 4 { return f64::NAN }
            let d = (k - 2.0) * (k - 3.0);
            k * (k + 1.0) * (k - 1.0) / d * m4 / (nz(m2) * m2) - 3.0 * (k - 1.0).powi(2) / d
        })),
        "Return Autocorrelation" => {
            let r = lag(c, 1, |a, b| a / b - 1.0);
            // each window of n+1 returns holds n pairs of one and the next
            one("AC1", roll(&r, n + 1, from, |w| {
                let (a, b) = (&w[1..], &w[..n]);
                let (ma, mb) = (mean(a), mean(b));
                let s = |f: &dyn Fn(f64, f64) -> f64| a.iter().zip(b).map(|(x, y)| f(x - ma, y - mb)).sum::<f64>();
                s(&|x, y| x * y) / nz((s(&|x, _| x * x) * s(&|_, y| y * y)).sqrt())
            }))
        }
        // 0.5 a random walk, above it trends: a j-bar return spreads as j^H
        "Hurst Exponent" => {
            let j = (n / 4).max(2);
            let ln: Vec<f64> = c.iter().map(|x| x.ln()).collect();
            let s = |k| roll(&lag(&ln, k, |a, b| a - b), n, from, dev);
            one("HURST", zip(&s(j), &s(1), |a, b| (a / nz(b)).ln() / (j as f64).ln()))
        }
        "Drawdown %" => one("DD", roll(c, n, from, |w| 100.0 * (w[n - 1] / nz(top(w)) - 1.0))),
        "Efficiency Ratio" => {
            let path = roll(&lag(c, 1, |a, b| (a - b).abs()), n, from, sum);
            one("ER", zip(&lag(c, n, |a, b| (a - b).abs()), &path, |m, p| m / nz(p)))
        }
        "Percentile Rank" => one("PCTR", roll(c, n, from, |w| {
            let x = w[n - 1];
            let (less, same) = w.iter().fold((0.0, 0.0), |a, v| (a.0 + (*v < x) as u8 as f64, a.1 + (*v == x) as u8 as f64));
            100.0 * (less + (same + 1.0) / 2.0) / k
        })),
        _ => vec![],
    }
}
