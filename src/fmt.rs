//! Numbers and times the way they are shown.
use chrono::{DateTime, TimeZone, Utc};
use chrono_tz::Tz;

/// 1234567.891 to "1,234,567.89".
pub fn commas(x: f64, places: usize) -> String {
    if !x.is_finite() { return "--".into() }
    let s = format!("{:.places$}", x.abs());
    let (whole, frac) = s.split_once('.').map_or((&s[..], ""), |(a, b)| (a, b));
    let mut out = String::with_capacity(s.len() + 8);
    if x < 0.0 && s.bytes().any(|c| (b'1'..=b'9').contains(&c)) { out.push('-') }
    for (i, c) in whole.chars().enumerate() {
        if i > 0 && (whole.len() - i) % 3 == 0 { out.push(',') }
        out.push(c);
    }
    if !frac.is_empty() { out.push('.'); out += frac }
    out
}

pub fn count(n: usize) -> String { commas(n as f64, 0) }

/// C's %.{digits}g: that many figures, no trailing zeros.
pub fn g(x: f64, digits: usize) -> String {
    if x == 0.0 { return "0".into() }
    if !x.is_finite() { return format!("{x}").to_lowercase() }
    let e: i32 = format!("{:.*e}", digits - 1, x).split_once('e').unwrap().1.parse().unwrap();
    let trim = |s: &str| if s.contains('.') { s.trim_end_matches('0').trim_end_matches('.').to_owned() } else { s.to_owned() };
    if e < -4 || e >= digits as i32 {
        let s = format!("{:.*e}", digits - 1, x);
        let (m, _) = s.split_once('e').unwrap();
        return format!("{}e{}{:02}", trim(m), if e < 0 { '-' } else { '+' }, e.abs());
    }
    trim(&format!("{:.*}", (digits as i32 - 1 - e) as usize, x))
}

pub fn digits_for(px: f64) -> usize {
    match px.abs() { p if !p.is_finite() || p == 0.0 => 2, p if p < 20.0 => 5, p if p < 2000.0 => 3, _ => 2 }
}

pub fn at(t: f64) -> Option<DateTime<Utc>> {
    if !t.is_finite() { return None }
    DateTime::from_timestamp(t.floor() as i64, ((t - t.floor()) * 1e9) as u32)
}

pub fn time(t: f64, pattern: &str) -> String { at(t).map_or("--".into(), |d| d.format(pattern).to_string()) }

pub fn stamp(t: f64, zone: Tz) -> String {
    at(t).map_or(String::new(), |d| zone.from_utc_datetime(&d.naive_utc()).format("%Y-%m-%d %H:%M:%S").to_string())
}

/// A duration a person reads at a glance.
pub fn span(sec: f64) -> String {
    #[allow(clippy::neg_cmp_op_on_partial_ord)]                 // NaN is none too
    if !(sec > 0.0) { return "none".into() }
    let s = sec as u64;
    let (d, h, m) = (s / 86400, s % 86400 / 3600, s % 3600 / 60);
    if d > 0 { format!("{}d {h}h", count(d as usize)) } else if h > 0 { format!("{h}h {m}m") }
    else if m > 0 { format!("{m}m") } else { format!("{s}s") }
}

#[test]
fn like_c() {
    for (x, d, want) in [(1.094445, 10, "1.094445"), (100000.0, 6, "100000"), (1e6, 6, "1e+06"), (0.00001234, 6, "1.234e-05"),
                         (-216.0912609123, 10, "-216.0912609"), (0.5, 6, "0.5"), (999999.9, 6, "1e+06")] {
        assert_eq!(g(x, d), want);
    }
    assert_eq!((commas(-1234567.891, 2), commas(-0.001, 2), commas(999.0, 0)), ("-1,234,567.89".into(), "0.00".into(), "999".into()));
}
