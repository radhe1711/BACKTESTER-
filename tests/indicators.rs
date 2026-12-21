//! Every indicator against figures from pandas, which the Python versions of
//! this program used (`indicators.json`, made from a random walk).
use market_replay::indicators::*;
use serde_json::Value;

#[test]
fn match_pandas() {
    let g: Value = serde_json::from_str(include_str!("indicators.json")).unwrap();
    let list = |v: &Value| v.as_array().unwrap().iter().map(|x| x.as_f64().unwrap_or(f64::NAN)).collect::<Vec<_>>();
    let col = |k: &str| list(&g["bars"][k]);
    let w = Window { open: col("open"), high: col("high"), low: col("low"), close: col("close"), vol: col("vol") };
    let rows: Vec<usize> = list(&g["rows"]).iter().map(|x| *x as usize).collect();
    let lines = g["lines"].as_object().unwrap();
    assert_eq!(lines.len(), LIST.len() * 2 - LIST.iter().filter(|l| l.2 == 7).count());
    let mut wrong = vec![];
    for (key, want) in lines {
        let (name, n) = key.split_once('|').unwrap();
        for from in [0, 400] {
            let got = compute(name, &w, n.parse().unwrap(), from);
            assert_eq!(got.len(), want.as_object().unwrap().len(), "{key}");
            for (label, v) in got {
                for (&r, x) in rows.iter().zip(list(&want[&label])).filter(|(r, _)| **r >= from) {
                    let ok = x.is_nan() && !v[r].is_finite() || (v[r] - x).abs() <= 1e-6 * (1.0 + x.abs());
                    if !ok { wrong.push(format!("{key} {label} at {r}: {} not {x}", v[r])) }
                }
            }
        }
    }
    assert!(wrong.is_empty(), "{}", wrong.join("\n"));
}
