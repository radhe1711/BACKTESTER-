//! A strategy run from a terminal, with no window.
use market_replay::{engine::{Feed, tf_name}, fmt::count, strategy::Strategy, tester::{Rules, Run, Series}};
use std::{io::Write, path::Path, process::ExitCode, time::Instant};

const USAGE: &str = "backtest STRATEGY.py DATA [TIMEFRAME-SECONDS] [--rules RULES.txt] [--trades OUT.csv]

Runs the strategy over the whole file and prints the report.  The timeframe is
the file's own unless you give one; 0 is every tick.";

fn go() -> Result<(), String> {
    let (mut args, mut rules, mut out) = (vec![], None, None);
    let mut it = std::env::args().skip(1);
    while let Some(a) = it.next() {
        match &a[..] {
            "--rules" | "-r" => rules = Some(it.next().ok_or("--rules needs a file")?),
            "--trades" => out = Some(it.next().ok_or("--trades needs a file")?),
            "-h" | "--help" => { println!("{USAGE}"); return Ok(()) }
            _ => args.push(a),
        }
    }
    let [strategy, data, rest @ ..] = &args[..] else { return Err(USAGE.into()) };
    let strategy = Strategy::load(Path::new(strategy))?;
    let text = match rules { Some(p) => std::fs::read_to_string(&p).map_err(|e| format!("{p}: {e}"))?, None => strategy.rules.clone() };
    let (rules, unknown) = Rules::parse(&text)?;
    if !unknown.is_empty() { eprintln!("not rules, ignored: {}", unknown.join(", ")) }
    let t = Instant::now();
    let feed = Feed::open(Path::new(data), &|n| eprint!("\r  {} rows read", count(n as usize)))?;
    let opened = t.elapsed().as_secs_f64();
    let tf = match rest.first() { Some(s) => s.parse().map_err(|_| format!("'{s}' is not a number of seconds"))?, None => feed.native.tf };
    if tf != feed.native.tf && !feed.timeframes().contains(&tf) { return Err(format!("this file cannot be shown at {tf} seconds; it is {}", tf_name(feed.native.tf))) }
    let bars = feed.bars(tf);
    let n = bars.len();
    let t = Instant::now();
    let mut run = Run::new(Series::of(&feed, bars.clone()), strategy.on(&bars)?, rules, 0);
    run.drain(|i| { if i & 0xffff == 0 { eprint!("\r  {} of {} bars   ", count(i), count(n)) } true });
    let took = t.elapsed().as_secs_f64();
    let r = run.result();
    eprint!("\r{:40}\r", "");
    println!("{}  {}  {} bars  opened in {opened:.2}s  run in {took:.2}s ({} bars/s)", feed.name, tf_name(tf), count(n), count((n as f64 / took.max(1e-9)) as usize));
    if !r.note.is_empty() { println!("  {}", r.note) }
    for (k, v) in r.rows() { println!("  {k:<22} {v}") }
    if let Some(p) = out {
        let mut w = std::io::BufWriter::new(std::fs::File::create(&p).map_err(|e| format!("{p}: {e}"))?);
        r.write_trades(&mut w).and_then(|_| w.flush()).map_err(|e| format!("{p}: {e}"))?;
    }
    Ok(())
}

fn main() -> ExitCode {
    match go() { Ok(()) => ExitCode::SUCCESS, Err(e) => { eprintln!("{e}"); ExitCode::from(2) } }
}
