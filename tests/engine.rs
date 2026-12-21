//! The replay as a person sees it, from files on disk.
use market_replay::engine::*;
use std::path::PathBuf;

/// Tests share one cache folder of their own, never the user's.
fn open(name: &str, text: &str) -> Feed {
    static DIR: std::sync::LazyLock<PathBuf> = std::sync::LazyLock::new(|| {
        let d = std::env::temp_dir().join(format!("mr-test-{}", std::process::id()));
        std::fs::create_dir_all(&d).unwrap();
        // SAFETY: set once, before any thread reads it
        unsafe { std::env::set_var("MARKET_REPLAY_CACHE", d.join("cache")) };
        d
    });
    let p = DIR.join(name);
    std::fs::write(&p, text).unwrap();
    Feed::open(&p, &|_| {}).unwrap()
}

fn five_minute() -> Feed {
    open("five.csv", "time,open,high,low,close,volume\n2024-03-04 09:15:00,100,110,90,105,10\n\
        2024-03-04 09:20:00,105,107,95,96,20\n2024-03-04 09:25:00,96,97,95,97,30\n2024-03-05 09:15:00,97,99,96,98,40\n")
}

#[test]
fn a_five_minute_candle_takes_five_minutes() {
    let mut f = five_minute();
    assert_eq!(f.native.tf, 300.0);
    let b = f.bars(300.0);
    f.advance(0.0);
    assert_eq!((f.reached(&b), f.closed(&b)), (1, 0));
    assert_eq!(f.last().unwrap(), Forming { open: 100.0, high: 100.0, low: 100.0, close: 100.0 });
    let mut seen = vec![];
    for _ in 0..299 {
        f.advance(1.0);
        assert_eq!((f.reached(&b), f.closed(&b)), (1, 0), "still forming");
        let l = f.last().unwrap();
        assert!(l.high <= 110.0 && l.low >= 90.0);
        seen.push(l.close);
    }
    assert!(seen.windows(2).any(|w| w[1] < w[0]) && seen.windows(2).any(|w| w[1] > w[0]), "it moves both ways");
    f.advance(1.0);
    assert_eq!((f.reached(&b), f.closed(&b)), (2, 1), "the next opens as this one closes");
}

#[test]
fn the_last_candle_forms_too_and_a_night_is_skipped() {
    let mut f = five_minute();
    let b = f.bars(300.0);
    f.advance(0.0);
    for _ in 0..3 { f.advance(300.0); }
    assert_eq!(f.i, 4, "the night went by in one step");
    assert!(!f.done());
    f.advance(299.0);
    assert!(!f.done() && f.closed(&b) == 3);
    f.advance(1.0);
    assert!(f.done() && f.closed(&b) == 4);
    assert_eq!(f.last().unwrap(), Forming { open: 97.0, high: 99.0, low: 96.0, close: 98.0 });
}

#[test]
fn every_tick_arrives_with_its_own_gap() {
    let mut f = open("ticks.csv", "time,bid,ask\n2024-03-04 09:00:00.000,1.0,1.2\n2024-03-04 09:00:00.250,1.1,1.3\n\
        2024-03-04 09:00:40.000,1.2,1.4\n2024-03-04 09:00:41.000,1.3,1.5\n2024-03-04 12:00:00.000,1.4,1.6\n");
    assert_eq!(f.native.tf, TICK);
    f.advance(0.0);
    assert_eq!(f.i, 1);
    f.advance(0.2);
    assert_eq!(f.i, 1);
    f.advance(0.05);
    assert_eq!(f.i, 2);
    for _ in 0..39 { f.advance(1.0); }
    assert_eq!(f.i, 2, "a quiet 40 seconds is waited out, not skipped");
    f.advance(0.75);
    assert_eq!(f.i, 3);
    f.advance(1.0);
    f.advance(0.01);
    assert_eq!(f.i, 5, "three hours shut are skipped");
    assert!((f.price() - 1.5).abs() < 1e-12, "the mid of bid and ask");
}

#[test]
fn bars_from_ticks_and_from_bars() {
    let mut text = "time,price,volume\n".to_owned();
    for i in 0..5000u32 {
        let t = 1709543700.0 + i as f64 * 0.37;
        text += &format!("{t},{},{}\n", 100.0 + ((i * 7919) % 101) as f64 / 10.0, i % 5);
    }
    let f = open("many.csv", &text);
    for tf in [1.0, 5.0, 60.0, 300.0] {
        // from the second bars in the cache, and straight from the ticks
        let (a, b) = (f.bars(tf), aggregate(&f.native, tf));
        for (x, y) in [(&a.ts, &b.ts), (&a.open, &b.open), (&a.high, &b.high), (&a.low, &b.low), (&a.close, &b.close),
                       (a.vol.as_ref().unwrap(), b.vol.as_ref().unwrap()), (a.starts.as_ref().unwrap(), b.starts.as_ref().unwrap())] {
            assert_eq!(x[..], y[..], "{tf}");
        }
    }
    let mut g = five_minute();
    assert_eq!(g.timeframes()[..3], [300.0, 900.0, 1800.0]);
    let q = g.bars(900.0);
    assert_eq!((q.len(), q.high[0], q.low[0], q.close[0], q.vol.as_ref().unwrap()[0]), (2, 110.0, 90.0, 97.0, 60.0));
    // the candle in progress never shows more than has happened
    let mut p = Partial::default();
    g.advance(0.0);
    g.advance(150.0);
    let (now, _) = p.read(&g, &q).unwrap();
    assert!(now.high < 110.0 && now.open == 100.0);
    g.advance(749.0);
    let (now, vol) = p.read(&g, &q).unwrap();
    assert_eq!((now.high, now.low, g.closed(&q)), (110.0, 90.0, 0));
    assert!(vol > 30.0 && vol < 60.0);
}

#[test]
fn synced_markets_share_one_instant() {
    let a = open("a.csv", "time,price\n1000,1\n1010,2\n1020,3\n");
    let b = open("b.csv", "time,price\n1015,1\n1030,2\n");
    let mut feeds = [a, b];
    let mut c = Clock { synced: true, ..Clock::default() };
    c.tick(&mut feeds, 0.0);
    assert_eq!((feeds[0].i, feeds[1].i), (1, 0));
    c.tick(&mut feeds, 15.0);
    assert_eq!((feeds[0].i, feeds[1].i), (2, 1));
    c.speed = 5.0;
    c.tick(&mut feeds, 3.0);
    assert!(feeds.iter().all(Feed::done));
}

#[test]
fn odd_files_load() {
    for (name, text, rows, kind_tf) in [
        ("mt4.csv", "2024.03.04,09:15,1,2,0.5,1.5,100\n2024.03.04,09:20,1.5,2,1,1.7,90\n", 2, 300.0),
        ("yf.csv", "Price,Close,High,Low,Open,Volume\nTicker,X,X,X,X,X\nDate,,,,,\n2024-03-04,1,2,0.5,1,10\n2024-03-05,1,2,0.5,1,10\n", 2, 86400.0),
        ("nse.csv", "Date,Open,High,Low,Close,Volume\n\"05-Mar-2024\",\"1,001.5\",1002,1000,1001,5\n04-Mar-2024,1000,1002,999,1001,5\n", 2, 86400.0),
        ("semi.csv", "1709543700123;1.1;1.2;3\n1709543700456;1.1;1.2;3\n", 2, TICK),
        ("lines.jsonl", "{\"t\":1709543700,\"price\":5}\n{\"t\":1709543701,\"price\":6}\n", 2, TICK),
        ("array.json", "[{\"time\":\"2024-03-04 09:15\",\"open\":1,\"high\":1,\"low\":1,\"close\":1}]", 1, 60.0),
    ] {
        let f = open(name, text);
        assert_eq!((f.rows(), f.native.tf), (rows, kind_tf), "{name}");
        assert!(f.native.ts[0] > 1.7e9 && f.native.ts.windows(2).all(|w| w[1] > w[0]), "{name}");
    }
    assert_eq!(open("nse.csv", "Date,Open,High,Low,Close\n05-Mar-2024,\"1,001.5\",1002,1000,1001\n").native.open[0], 1001.5);
}
