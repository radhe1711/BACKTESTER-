//! The money, checked by hand.
use market_replay::engine::{Bars, TICK};
use market_replay::strategy::{Signal, Strategy};
use market_replay::tester::*;
use std::sync::Arc;

fn bars(rows: &[[f64; 4]]) -> Bars {
    let c = |k: usize| rows.iter().map(|r| r[k]).collect::<Vec<_>>().into();
    Bars { ts: (0..rows.len()).map(|i| i as f64 * 60.0).collect::<Vec<_>>().into(), open: c(0), high: c(1), low: c(2), close: c(3), vol: None, starts: None, tf: 60.0 }
}

/// Answers from a script: what to want after each bar.
fn script(v: &'static [(usize, i32)]) -> Box<dyn Signal> {
    Box::new(move |done: usize, _| Ok(v.iter().find(|x| x.0 == done - 1).map(|x| (x.1, 1.0))))
}

fn run(rows: &[[f64; 4]], v: &'static [(usize, i32)], rules: &str) -> Report {
    let s = Series { bars: Arc::new(bars(rows)), spread: None, ticks: None };
    let mut r = Run::new(s, script(v), Rules::parse(rules).unwrap().0, 0);
    r.drain(|_| true);
    r.result()
}

const FLAT: [f64; 4] = [100.0, 101.0, 99.0, 100.0];

#[test]
fn filled_at_the_next_open_with_every_cost() {
    let r = run(&[FLAT, FLAT, [102.0, 103.0, 101.0, 103.0], [110.0, 111.0, 109.0, 110.0], FLAT], &[(1, 1), (2, 0)],
        "size = 10\nspread = 0.2\nslippage = 1%\ncommission = 1%");
    let t = &r.trades[0];
    let (buy, sell) = ((102.0 + 0.1) * 1.01, (110.0 - 0.1) * 0.99);
    let fee = 10.0 * (buy + sell) * 0.01;
    assert_eq!((t.entry_i, t.exit_i, t.entry, t.exit), (2, 3, buy, sell));
    assert!((t.pnl - (10.0 * (sell - buy) - fee)).abs() < 1e-9);
    assert!((r.equity[4] - 100000.0 - t.pnl).abs() < 1e-9);
}

#[test]
fn stops_targets_and_gaps() {
    let one = |last: [f64; 4], rules: &str| {
        let r = run(&[FLAT, FLAT, FLAT, last, FLAT], &[(1, 1)], rules);
        (r.trades[0].exit, r.trades[0].reason)
    };
    assert_eq!(one([100.0, 101.0, 94.0, 96.0], "size=1\nstop loss=5"), (95.0, "stop"));
    assert_eq!(one([90.0, 91.0, 89.0, 90.0], "size=1\nstop loss=5"), (90.0, "stop"));
    assert_eq!(one([100.0, 106.0, 99.0, 100.0], "size=1\ntake profit=5"), (105.0, "target"));
    assert_eq!(one([108.0, 109.0, 107.0, 108.0], "size=1\ntake profit=5"), (108.0, "target"));
    assert_eq!(one([100.0, 106.0, 94.0, 100.0], "size=1\nstop loss=5\ntake profit=5"), (95.0, "stop"));
}

#[test]
fn a_trailing_stop_follows_the_price_and_never_backs_off() {
    let r = run(&[FLAT, FLAT, [100.0, 110.0, 99.5, 110.0], [110.0, 120.0, 109.0, 118.0], [118.0, 119.0, 100.0, 101.0]], &[(1, 1)], "size=1\ntrailing stop=10");
    assert_eq!((r.trades[0].exit, r.trades[0].reason), (108.0, "trailing stop"));
}

#[test]
fn ticks_settle_which_came_first() {
    // the bar holds both levels; its ticks reach the target first
    let p = vec![100.0, 100.0, 100.0, 100.0, 105.5, 94.0, 100.0];
    let c = |v: &[f64]| v.to_vec().into();
    let ticks = Bars { ts: c(&[0.0, 60.0, 120.0, 180.0, 190.0, 200.0, 240.0]), open: c(&p), high: c(&p), low: c(&p), close: c(&p), vol: None, starts: None, tf: TICK };
    let b = Arc::new(market_replay::engine::aggregate(&ticks, 60.0));
    let go = |ticks| {
        let mut r = Run::new(Series { bars: b.clone(), spread: None, ticks }, script(&[(1, 1)]), Rules::parse("size=1\nstop loss=5\ntake profit=5").unwrap().0, 0);
        r.drain(|_| true);
        let t = r.trades[0].clone();
        (t.exit, t.exit_ts, t.reason)
    };
    assert_eq!(go(None), (95.0, 180.0, "stop"));
    assert_eq!(go(Some(ticks)), (105.5, 190.0, "target"));
}

#[test]
fn latency_delays_the_fill() {
    let p: Vec<f64> = (0..10).map(|i| 100.0 + i as f64).collect();
    let c = |v: &[f64]| v.to_vec().into();
    let b = Bars { ts: (0..10).map(|i| i as f64 * 0.1).collect::<Vec<_>>().into(), open: c(&p), high: c(&p), low: c(&p), close: c(&p), vol: None, starts: None, tf: TICK };
    let always = || Box::new(|_, _| Ok(Some((1, 1.0)))) as Box<dyn Signal>;
    let entry = |rules: &str| {
        let mut r = Run::new(Series { bars: Arc::new(b.clone()), spread: None, ticks: None }, always(), Rules::parse(rules).unwrap().0, 0);
        r.drain(|_| true);
        r.trades[0].entry
    };
    assert_eq!((entry("size=1"), entry("size=1\nlatency=250")), (102.0, 104.0));
}

#[test]
fn a_forward_test_gives_the_backtests_trades() {
    let rows: Vec<[f64; 4]> = (0..500).map(|i| { let p = 100.0 + (i as f64 / 9.0).sin() * 8.0; [p, p + 1.0, p - 1.0, p + 0.3] }).collect();
    let want = || Box::new(|done: usize, _| Ok(Some((if (done / 13).is_multiple_of(2) { 1 } else { -1 }, 1.0)))) as Box<dyn Signal>;
    let rules = || Rules::parse("stop loss=3\ntake profit=4\nsize=50%").unwrap().0;
    let s = || Series { bars: Arc::new(bars(&rows)), spread: None, ticks: None };
    let mut a = Run::new(s(), want(), rules(), 0);
    a.drain(|_| true);
    let mut b = Run::new(s(), want(), rules(), 0);
    for i in 1..=500 {
        b.advance(i, i - 1, |_| true);
        assert!(b.equity.len() < i.max(2), "nothing is decided on a bar still forming");
    }
    b.advance(500, 500, |_| true);
    assert!(b.finished && a.trades.len() > 10);
    let key = |r: &Run| r.trades.iter().map(|t| (t.entry_i, t.exit_i, t.pnl)).collect::<Vec<_>>();
    assert_eq!(key(&a), key(&b));
    // switched on half way: what came before is history, not traded
    let mut c = Run::new(s(), want(), rules(), 250);
    c.advance(400, 399, |_| true);
    assert!(c.trades[0].entry_i > 250);
}

#[test]
fn rules_read_and_refused() {
    let (r, odd) = Rules::parse("stop_loss: 2%  # why\nsize = 1.5 lots\nlot size=100,000\nstop los = 3\nno trade = 22:00-02:00 Asia/Kolkata").unwrap();
    assert_eq!((r.stop, r.size, r.size_pct, r.lot, odd), (0.02, 1.5, false, 100000.0, vec!["stop los".to_owned()]));
    for bad in ["capital=0", "size=abc", "stop loss=-1", "max drawdown=200", "no trade=5", "report timezone=Mars", "long only=maybe"] {
        assert!(Rules::parse(bad).is_err(), "{bad}");
    }
    assert!(Rules::parse(&template()).unwrap().1.is_empty());
}

#[test]
fn a_python_file_trades() {
    let dir = tempfile::tempdir().unwrap();
    let write = |text: &str| { let p = dir.path().join("s.py"); std::fs::write(&p, text).unwrap(); p };
    let go = |text: &str| {
        let s = Strategy::load(&write(text))?;
        let b = Arc::new(bars(&[FLAT; 6]));
        let mut r = Run::new(Series { bars: b.clone(), spread: None, ticks: None }, s.on(&b)?, Rules::parse("size=1").unwrap().0, 0);
        r.drain(|_| true);
        Ok::<_, String>((r.trades.iter().map(|t| (t.entry_i, t.exit_i, t.qty)).collect::<Vec<_>>(), r.note.clone()))
    };
    // sees every bar up to the one just closed, and nothing after it
    let ok = "import numpy as np\nkept = []\ndef signal(bars, pos):\n    kept.append(bars['close'])\n    n = bars['ts'].size\n    \
        assert bars['ts'][-1] == (n - 1) * 60 and np.isnan(bars['vol']).all() and all(k.size == i + 2 for i, k in enumerate(kept))\n    \
        return (np.int64(1), 2) if n == 2 else 0 if n == 4 else None\n";
    assert_eq!(go(ok).unwrap(), (vec![(2, 4, 2.0)], String::new()));
    assert!(go("def signal(bars, pos):\n    return 1 / 0\n").unwrap().1.contains("ZeroDivisionError"));
    let said = go("def signal(bars, pos):\n    return 'buy'\n").unwrap().1;
    assert!(said.contains("'buy'"), "{said}");
    assert!(go("def signal(bars, pos):\n    return 5\n").unwrap().1.contains("must be 1"));
    assert!(go("x = 1\n").unwrap_err().contains("no signal"));
    assert!(go("import nothing_here\n").unwrap_err().contains("failed to load"));
}
