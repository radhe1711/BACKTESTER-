//! Timestamps out of text and numbers, as float64 epoch seconds.
//!
//! A broker's clock column has one shape all the way down, so the shape is
//! worked out once from a sample (`Clock::sniff`) and each row then costs a
//! few integer operations.  A row that does not fit the fast shape goes
//! through `slow`, which copes with month names, AM/PM and zone suffixes.

/// Civil date to days since 1970-01-01 (Hinnant's days_from_civil).
pub fn days(y: i64, m: i64, d: i64) -> i64 {
    let y = y - (m <= 2) as i64;
    let era = y.div_euclid(400);
    let yoe = y - era * 400;
    let doy = (153 * (if m > 2 { m - 3 } else { m + 9 }) + 2) / 5 + d - 1;
    let doe = yoe * 365 + yoe / 4 - yoe / 100 + doy;
    era * 146097 + doe - 719468
}

fn date(y: i64, m: i64, d: i64) -> Option<f64> {
    let y = if y < 100 { if y < 70 { y + 2000 } else { y + 1900 } } else { y };
    let long = [31, 28 + ((y % 4 == 0 && y % 100 != 0) || y % 400 == 0) as i64,
                31, 30, 31, 30, 31, 31, 30, 31, 30, 31];
    let ok = (1800..=2200).contains(&y) && (1..=12).contains(&m) && d >= 1 && d <= long[m as usize - 1];
    ok.then(|| days(y, m, d) as f64 * 86400.0)
}

#[derive(Clone, Copy, Debug, PartialEq)]
pub enum Num { Seconds, Millis, Micros, Nanos, Ymd, YmdHms }

impl Num {
    /// What a column of numbers counts, judged by how big they are.
    pub fn of(max: f64) -> Num {
        match max.abs() {
            m if (1.9e7..2.2e7).contains(&m) => Num::Ymd,
            m if (1.9e13..2.2e13).contains(&m) => Num::YmdHms,
            m if m < 1e11 => Num::Seconds,
            m if m < 1e14 => Num::Millis,
            m if m < 1e17 => Num::Micros,
            _ => Num::Nanos,
        }
    }

    pub fn seconds(self, x: f64) -> f64 {
        let ymd = |v: i64| date(v / 10000, v / 100 % 100, v % 100).unwrap_or(f64::NAN);
        match self {
            _ if !x.is_finite() => f64::NAN,
            Num::Seconds => x,
            Num::Millis => x / 1e3,
            Num::Micros => x / 1e6,
            Num::Nanos => x / 1e9,
            Num::Ymd => ymd(x as i64),
            Num::YmdHms => {
                let v = x as i64;
                ymd(v / 1_000_000) + (v / 10000 % 100 * 3600 + v / 100 % 100 * 60 + v % 100) as f64
            }
        }
    }
}

/// Which of the first two numbers in 03/04/2024 is the day.
#[derive(Clone, Copy, Debug, PartialEq)]
pub enum Order { Ymd, Dmy, Mdy }

/// How to read a clock column.
#[derive(Clone, Copy, Debug, PartialEq)]
pub enum Clock { Number(Num), Text(Order) }

/// How to read a time-of-day column that sits next to a date column.
#[derive(Clone, Copy, Debug, PartialEq)]
pub enum DayClock { Seconds, Hhmmss, Text }

fn two(s: &[u8], at: usize) -> Option<i64> {
    let (a, b) = (s.get(at)?.wrapping_sub(48), s.get(at + 1)?.wrapping_sub(48));
    (a < 10 && b < 10).then(|| a as i64 * 10 + b as i64)
}

pub fn trim(mut s: &[u8]) -> &[u8] {
    while let [b' ' | b'\t' | b'"' | b'\r', rest @ ..] = s { s = rest }
    while let [rest @ .., b' ' | b'\t' | b'"' | b'\r'] = s { s = rest }
    s
}

/// `HH:MM[:SS[.frac]]`, also `H:MM`, to seconds of the day.
pub fn day_seconds(s: &[u8]) -> Option<f64> {
    let (h, r) = if s.get(1) == Some(&b':') {
        let h = s[0].wrapping_sub(48);
        if h > 9 { return None }
        (h as i64, &s[1..])
    } else { (two(s, 0)?, &s[2..]) };
    if r.first() != Some(&b':') { return None }
    let m = two(r, 1)?;
    if h > 24 || m > 59 { return None }
    let r = &r[3..];
    if r.is_empty() { return Some((h * 3600 + m * 60) as f64) }
    if r[0] != b':' { return None }
    let sec = two(r, 1)?;
    if sec > 60 { return None }
    let whole = (h * 3600 + m * 60 + sec) as f64;
    let r = &r[3..];
    if r.is_empty() { return Some(whole) }
    if !matches!(r[0], b'.' | b',') || r.len() < 2 || r.len() > 16 { return None }
    let mut frac = 0i64;
    for &c in &r[1..] {
        let c = c.wrapping_sub(48);
        if c > 9 { return None }
        frac = frac * 10 + c as i64;
    }
    Some(whole + frac as f64 / 10f64.powi(r.len() as i32 - 1))
}

fn fast(s: &[u8], order: Order) -> Option<f64> {
    let sep = |c: u8| matches!(c, b'-' | b'.' | b'/');
    let (day, rest) = match order {
        Order::Ymd => {
            let y = two(s, 0)? * 100 + two(s, 2)?;
            if sep(*s.get(4)?) {
                if s.get(7) != Some(&s[4]) { return None }
                (date(y, two(s, 5)?, two(s, 8)?)?, &s[10..])
            } else {
                (date(y, two(s, 4)?, two(s, 6)?)?, &s[8..])
            }
        }
        _ => {
            if !sep(*s.get(2)?) || s.get(5) != Some(&s[2]) { return None }
            let (a, b) = (two(s, 0)?, two(s, 3)?);
            let y = two(s, 6)? * 100 + two(s, 8)?;
            let (d, m) = if order == Order::Dmy { (a, b) } else { (b, a) };
            (date(y, m, d)?, &s[10..])
        }
    };
    match rest {
        [] => Some(day),
        [b' ' | b'T' | b't', t @ ..] => Some(day + day_seconds(t)?),
        _ => None,
    }
}

fn month(s: &[u8]) -> Option<i64> {
    let s = s.get(..3)?.to_ascii_lowercase();
    [b"jan", b"feb", b"mar", b"apr", b"may", b"jun", b"jul", b"aug", b"sep", b"oct", b"nov", b"dec"]
        .iter().position(|m| m[..] == s[..]).map(|i| i as i64 + 1)
}

/// Anything else a person or an exchange writes: `04-MAR-2024 09:15`,
/// `3/4/2024 1:30 PM`, `2024-03-04T09:15:00+05:30`, `... GMT+0200`.
pub fn slow(s: &[u8], order: Order) -> Option<f64> {
    let mut parts: Vec<&[u8]> = vec![];       // the date's three pieces, in order
    let mut clock: Option<f64> = None;
    let (mut pm, mut offset, mut i) = (None, 0.0, 0);
    while i < s.len() {
        let c = s[i];
        let run = |f: fn(&u8) -> bool| s[i..].iter().position(|c| !f(c)).unwrap_or(s.len() - i);
        if c.is_ascii_digit() {
            let n = run(u8::is_ascii_digit);
            if clock.is_none() && s.get(i + n) == Some(&b':') {
                let end = s[i..].iter().position(|c| !(c.is_ascii_digit() || matches!(c, b':' | b'.' | b',')))
                    .map_or(s.len(), |k| i + k);
                clock = Some(day_seconds(&s[i..end])?);
                i = end;
                continue;
            }
            if n == 6 && parts.len() == 3 && clock.is_none() {
                let v = |k| two(s, i + k);                    // HistData: 20240304 091500
                clock = Some((v(0)? * 3600 + v(2)? * 60 + v(4)?) as f64);
                i += n;
                continue;
            }
            if parts.len() >= 3 { return None }
            if n == 8 && parts.is_empty() {
                parts.extend([&s[i..i + 4], &s[i + 4..i + 6], &s[i + 6..i + 8]]);
            } else {
                parts.push(&s[i..i + n]);
            }
            i += n;
        } else if c.is_ascii_alphabetic() {
            let n = run(u8::is_ascii_alphabetic);
            let w = s[i..i + n].to_ascii_lowercase();
            match &w[..] {
                b"am" => pm = Some(false),
                b"pm" => pm = Some(true),
                b"t" | b"z" | b"utc" | b"gmt" | b"mon" | b"tue" | b"wed" | b"thu" | b"fri" | b"sat" | b"sun" => {}
                w if month(w).is_some() && parts.len() < 3 => parts.push(&s[i..i + n]),
                _ => return None,
            }
            i += n;
        } else if clock.is_some() && matches!(c, b'+' | b'-') {
            let d: Vec<u8> = s[i + 1..].iter().copied().filter(|&c| c != b':').collect();
            offset = (two(&d, 0)? * 3600 + if d.len() > 2 { two(&d, 2)? * 60 } else { 0 }) as f64;
            if c == b'-' { offset = -offset }
            break;
        } else {
            i += 1;
        }
    }
    let [a, b, c] = parts[..] else { return None };
    let num = |p: &[u8]| std::str::from_utf8(p).ok()?.parse::<i64>().ok();
    let day = if let Some(m) = month(a) { date(num(c)?, m, num(b)?) }
        else if let Some(m) = month(b) {
            if a.len() == 4 { date(num(a)?, m, num(c)?) } else { date(num(c)?, m, num(a)?) }
        }
        else if a.len() == 4 { date(num(a)?, num(b)?, num(c)?) }
        else if order == Order::Dmy { date(num(c)?, num(b)?, num(a)?) }
        else if order == Order::Mdy { date(num(c)?, num(a)?, num(b)?) }
        else { None }?;
    let mut t = clock.unwrap_or(0.0);
    if let Some(pm) = pm {
        let twelve = (43200.0..46800.0).contains(&t);
        if pm && !twelve { t += 43200.0 } else if !pm && twelve { t -= 43200.0 }
    }
    Some(day + t - offset)
}

/// A decimal number.  Correctly rounded: digits that fit 2^53 and a power of
/// ten a double holds exactly divide to the nearest double, and the rest go
/// to the standard library.  Empty, `null` and the like are NaN.
pub fn number(s: &[u8]) -> f64 {
    const TEN: [f64; 23] = [1e0, 1e1, 1e2, 1e3, 1e4, 1e5, 1e6, 1e7, 1e8, 1e9, 1e10, 1e11, 1e12,
        1e13, 1e14, 1e15, 1e16, 1e17, 1e18, 1e19, 1e20, 1e21, 1e22];
    let (neg, d) = match s { [b'-', r @ ..] => (true, r), _ => (false, s) };
    let (mut m, mut dot, mut any) = (0u64, usize::MAX, false);
    if d.len() <= 17 {
        let mut ok = true;
        for (i, &c) in d.iter().enumerate() {
            let v = c.wrapping_sub(48);
            if v < 10 { m = m * 10 + v as u64; any = true }
            else if c == b'.' && dot == usize::MAX { dot = i }
            else { ok = false; break }
        }
        if ok && any && m < 1 << 53 {
            let places = if dot == usize::MAX { 0 } else { d.len() - 1 - dot };
            let x = m as f64 / TEN[places];
            return if neg { -x } else { x };
        }
    }
    let t = trim(s);
    if t.is_empty() { return f64::NAN }
    if t.len() != s.len() { return number(t) }
    let text = std::str::from_utf8(t).unwrap_or("");
    text.parse().unwrap_or_else(|_| {
        // "1,234.50", which spreadsheets and exchanges both write
        if text.contains(',') { text.replace(',', "").parse().unwrap_or(f64::NAN) } else { f64::NAN }
    })
}

fn is_number(s: &[u8]) -> bool {
    !s.is_empty() && s.iter().all(|c| c.is_ascii_digit() || matches!(c, b'.' | b'-' | b'+' | b'e' | b'E'))
        && number(s).is_finite()
}

impl Clock {
    /// Work the shape out from a sample of the column, taken from all over
    /// the file.  None when nothing in it reads as a time.
    pub fn sniff(sample: &[&[u8]]) -> Option<Clock> {
        let sample: Vec<&[u8]> = sample.iter().map(|s| trim(s)).filter(|s| !s.is_empty()).collect();
        if !sample.is_empty() && sample.iter().all(|s| is_number(s)) {
            let max = sample.iter().map(|s| number(s).abs()).fold(0.0, f64::max);
            return Some(Clock::Number(Num::of(max)));
        }
        // 03/04/2024 is two different days.  A 13 or more in either place
        // settles it for the whole file; failing that, the reading that keeps
        // the rows in order and close together is the right one.
        let mut best: Option<(usize, usize, f64, Order)> = None;
        for order in [Order::Ymd, Order::Mdy, Order::Dmy] {
            let t: Vec<f64> = sample.iter().filter_map(|s| fast(s, order).or_else(|| slow(s, order))).collect();
            if t.is_empty() { continue }
            let back = t.windows(2).filter(|w| w[1] < w[0]).count();
            let fwd = t.windows(2).filter(|w| w[1] > w[0]).count();
            let lo = t.iter().copied().fold(f64::INFINITY, f64::min);
            let hi = t.iter().copied().fold(f64::NEG_INFINITY, f64::max);
            let key = (sample.len() - t.len(), back.min(fwd), hi - lo, order);
            if best.is_none_or(|b| (key.0, key.1).cmp(&(b.0, b.1)).then(key.2.total_cmp(&b.2)).is_lt()) {
                best = Some(key);
            }
        }
        best.map(|b| Clock::Text(b.3))
    }

    pub fn read(self, s: &[u8]) -> f64 {
        match self {
            Clock::Number(n) => n.seconds(number(s)),
            Clock::Text(o) => fast(s, o).or_else(|| {
                let t = trim(s);
                if t.is_empty() { return None }
                fast(t, o).or_else(|| slow(t, o))
            }).unwrap_or(f64::NAN),
        }
    }
}

impl DayClock {
    pub fn sniff(sample: &[&[u8]]) -> DayClock {
        let sample: Vec<&[u8]> = sample.iter().map(|s| trim(s)).filter(|s| !s.is_empty()).collect();
        if sample.is_empty() || !sample.iter().all(|s| is_number(s)) { return DayClock::Text }
        // 091500 and 33300 are both a quarter past nine
        if sample.iter().any(|s| number(s) > 86400.0) || sample.iter().all(|s| s.len() == 6) {
            DayClock::Hhmmss
        } else { DayClock::Seconds }
    }

    pub fn read(self, s: &[u8]) -> f64 {
        match self {
            DayClock::Seconds => number(s),
            DayClock::Hhmmss => {
                let x = number(s);
                let v = x as i64;
                if x.is_finite() { (v / 10000 * 3600 + v / 100 % 100 * 60 + v % 100) as f64 } else { f64::NAN }
            }
            DayClock::Text => day_seconds(s).or_else(|| {
                let t = trim(s);
                day_seconds(t).or_else(|| slow(&[b"1970-01-01 ", t].concat(), Order::Ymd))
            }).unwrap_or(f64::NAN),
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn numbers_match_the_standard_library() {
        for s in ["1.08650", "-0.00005", "22000", "123456789.123456", "1e-7", ".5", "5.", "0.1", "17976931348623157"] {
            assert_eq!(number(s.as_bytes()), s.parse::<f64>().unwrap(), "{s}");
        }
        assert_eq!(number(b"\"1,234.5\""), 1234.5);
        for s in ["", "null", "-", "NaN", "."] { assert!(number(s.as_bytes()).is_nan(), "{s}") }
    }

    #[test]
    fn clocks() {
        let t = 1709543700.0;                                 // 2024-03-04 09:15:00 UTC
        for s in ["2024-03-04 09:15:00", "2024.03.04 09:15", "2024/03/04T09:15:00.000", "20240304 09:15:00", "20240304 091500",
                  "04-Mar-2024 09:15", "Mar 4, 2024 9:15 AM", "2024-03-04T14:45:00+05:30", "2024-03-04T09:15:00Z",
                  "2024-03-04 11:15:00 GMT+0200", "1709543700", "1709543700000", "20240304091500"] {
            let c = Clock::sniff(&[s.as_bytes()]).unwrap();
            assert_eq!(c.read(s.as_bytes()), t, "{s} as {c:?}");
        }
        assert_eq!(Clock::sniff(&[b"hello"]), None);
        assert!(Clock::Text(Order::Ymd).read(b"2024-02-30").is_nan());
    }

    #[test]
    fn day_first_or_month_first() {
        let f = |v: &[&str]| Clock::sniff(&v.iter().map(|s| s.as_bytes()).collect::<Vec<_>>()).unwrap();
        assert_eq!(f(&["12/01/2024", "13/01/2024"]), Clock::Text(Order::Dmy));
        assert_eq!(f(&["01/12/2024", "01/13/2024"]), Clock::Text(Order::Mdy));
        // no 13 anywhere: three days running, not three months running
        assert_eq!(f(&["04/03/2024", "05/03/2024", "06/03/2024"]), Clock::Text(Order::Dmy));
        assert_eq!(f(&["03/04/2024", "03/05/2024", "03/06/2024"]), Clock::Text(Order::Mdy));
    }

    #[test]
    fn times_of_day() {
        assert_eq!(day_seconds(b"09:15:00.250"), Some(33300.25));
        assert_eq!(DayClock::sniff(&[b"091500", b"091600"]).read(b"091500"), 33300.0);
        assert_eq!(DayClock::Text.read(b"1:30 PM"), 48600.0);
    }
}
