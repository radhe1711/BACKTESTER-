//! The window, driven the way a person would.  Set SHOTS to a folder to keep
//! a picture of each step.
use std::path::PathBuf;
use std::time::Duration;

use eframe::egui::{Key, Modifiers, accesskit::Role, vec2};
use egui_kittest::{Harness, kittest::{NodeT, Queryable}};
use market_replay::ui::App;

fn window(files: Vec<PathBuf>) -> Harness<'static, App> {
    let mut h = Harness::builder().with_size(vec2(1480.0, 900.0)).wgpu().build_eframe(|cc| App::new(cc, files, true));
    wait(&mut h, |h| h.query_by_label_contains("PAUSED").is_some());
    h
}

fn wait(h: &mut Harness<'static, App>, ok: impl Fn(&Harness<'static, App>) -> bool) {
    for _ in 0..1500 {
        h.step();
        if ok(h) { return h.run_steps(3) }
        std::thread::sleep(Duration::from_millis(10));
    }
    panic!("waited 15 s for nothing; the window says {:?}", h.root().children_recursive().filter_map(|n| n.value().or(n.accesskit_node().label())).collect::<Vec<_>>());
}

fn shot(h: &mut Harness<'static, App>, name: &str) {
    if let Some(d) = std::env::var_os("SHOTS") { h.render().unwrap().save(PathBuf::from(d).join(format!("{name}.png"))).unwrap() }
}

/// 5-minute bars and ticks of a market that goes up and down.
fn files() -> (tempfile::TempDir, Vec<PathBuf>) {
    let d = tempfile::tempdir().unwrap();
    // SAFETY: the only test here, before the program starts a thread
    unsafe { std::env::set_var("MARKET_REPLAY_CACHE", d.path().join("cache")) };
    let wave = |i: usize| 100.0 + 10.0 * (i as f64 / 25.0).sin() + (i % 7) as f64 * 0.1;
    let mut bars = "time,open,high,low,close,volume\n".to_owned();
    for i in 0..5000 {
        let (o, c) = (wave(i), wave(i + 1));
        bars += &format!("{},{o:.2},{:.2},{:.2},{c:.2},{}\n", 1_700_000_100 + i * 300, o.max(c) + 0.3, o.min(c) - 0.3, 100 + i % 50);
    }
    let mut ticks = "time,bid,ask\n".to_owned();
    for i in 0..20000 { ticks += &format!("{},{:.3},{:.3}\n", 1_700_000_100_000u64 + i as u64 * 500, wave(i / 40) , wave(i / 40) + 0.02) }
    let out = [("BARS.csv", bars), ("TICKS.csv", ticks)].map(|(n, s)| { let p = d.path().join(n); std::fs::write(&p, s).unwrap(); p });
    (d, out.into())
}

const STRATEGY: &str = "RULES = 'size = 3'\n\ndef signal(bars, pos):\n    c = bars['close']\n    if len(c) < 10: return None\n    return 1 if c[-1] > c[-10] else -1\n";

#[test]
fn the_window_does_what_it_says() {
    let (d, f) = files();
    let mut h = window(f);
    // small sets open as charts, on the file's own timeframe
    wait(&mut h, |h| h.query_by_label_contains("2 markets / 2 charts").is_some());
    shot(&mut h, "1-opened");
    h.get_by_label("1 day/s").click();
    h.step();
    h.key_press(Key::Space);
    wait(&mut h, |h| h.query_by_label_contains("PLAYING").is_some());
    std::thread::sleep(Duration::from_millis(1500));
    h.run_steps(5);
    h.key_press(Key::Space);
    wait(&mut h, |h| h.query_by_label_contains("PAUSED").is_some());
    shot(&mut h, "2-played");

    // the ticks as candles, and back
    let is = |h: &Harness<'static, App>| { let c = &h.state().workspace()["charts"]; c.as_array().unwrap().iter().find(|c| c["path"].as_str().unwrap().ends_with("TICKS.csv")).map(|c| (c["view"].clone(), c["tf"].clone())).unwrap() };
    assert_eq!(is(&h), ("Quotes".into(), 60.0.into()));
    for want in ["Candles", "Quotes"] {
        h.get_by_label("View").click();
        h.run_steps(3);
        h.get_by_label(want).click();
        h.run_steps(3);
        std::thread::sleep(Duration::from_millis(100));
        h.run_steps(3);
        assert_eq!(is(&h), (want.into(), 60.0.into()));
        if want == "Candles" { shot(&mut h, "2-ticks-as-candles") }
    }

    h.key_press_modifiers(Modifiers::COMMAND, Key::I);
    h.run_steps(3);
    h.get_by_label("RSI").click();
    h.get_by_label("SMA").click();
    h.run_steps(2);
    shot(&mut h, "3-indicators");
    h.get_by_label("OK").click();
    h.run_steps(3);
    shot(&mut h, "4-with-indicators");

    h.key_press_modifiers(Modifiers::COMMAND, Key::G);
    h.run_steps(3);
    shot(&mut h, "5-wall");
    h.key_press_modifiers(Modifiers::COMMAND, Key::G);
    h.run_steps(3);

    let s = d.path().join("up.py");
    std::fs::write(&s, STRATEGY).unwrap();
    h.key_press_modifiers(Modifiers::COMMAND, Key::T);
    h.run_steps(3);
    let line = h.get_by_role_and_label(Role::TextInput, "Strategy file");
    line.focus();
    line.type_text(s.to_str().unwrap());
    h.run_steps(2);
    h.key_press(Key::Tab);
    h.run_steps(3);
    // the strategy's own rules came with it
    assert!(h.query_by_label_contains("size 3 units").is_some());
    shot(&mut h, "6-tester");
    h.get_by_label("Run").click();
    wait(&mut h, |h| h.query_by_label_contains("backtest of up.py").is_some());
    assert!(h.query_by_label_contains("Not rules").is_none());
    shot(&mut h, "7-report");

    // the same strategy, trading as the replay goes, and again from the top
    h.key_press_modifiers(Modifiers::COMMAND, Key::T);
    h.run_steps(3);
    h.get_by_label_contains("Forward test").click();
    h.run_steps(2);
    h.get_by_label("Run").click();
    wait(&mut h, |h| h.query_by_label_contains("TEST BARS").is_some());
    h.key_press(Key::R);
    h.key_press(Key::Space);
    let trades = |h: &Harness<'static, App>| {
        let s = h.get_by_label_contains("TEST BARS").accesskit_node().value().unwrap();
        s.split("   ").last().unwrap().split(' ').next().unwrap().parse::<usize>().unwrap()
    };
    wait(&mut h, |h| trades(h) >= 5);
    shot(&mut h, "8-forward");
    h.key_press(Key::Space);
    h.get_by_label("Stop Test").click();
    wait(&mut h, |h| h.query_by_label_contains("forward test of up.py").is_some());

    // a workspace brings back the same files and charts
    let was = h.state().workspace();
    let ctx = h.ctx.clone();
    h.state_mut().restore_workspace(was.clone(), &ctx).unwrap();
    wait(&mut h, |h| h.query_by_label_contains("2 markets / 2 charts").is_some());
    let now = h.state().workspace();
    assert_eq!(now, was);
    // one from the Python versions, where the view was a setting of its own
    let old = serde_json::json!({ "version": 1, "files": was["files"], "indicators": [["RSI", 9], ["no such", 3]], "speed": 40, "mode": "Synced", "wall": false,
        "charts": [{ "path": was["files"][1], "tf": 60.0, "view": "Quotes", "follow": false, "indicators": [] }] });
    h.state_mut().restore_workspace(old, &ctx).unwrap();
    wait(&mut h, |h| h.query_by_label_contains("2 markets / 1 charts").is_some());
    let now = h.state().workspace();
    assert_eq!((&now["charts"][0]["view"], &now["charts"][0]["tf"], &now["charts"][0]["follow"], &now["mode"], &now["speed"]), (&"Quotes".into(), &60.0.into(), &false.into(), &"Synced".into(), &40.into()));
    assert_eq!(now["indicators"], serde_json::json!([["RSI", 9]]));
}
