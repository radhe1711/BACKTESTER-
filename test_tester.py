"""Tester self-check: python test_tester.py   (needs sample_data/)

Checks the three things a backtest can quietly get wrong -- look-ahead, the
fill price, and the arithmetic of a metric -- on bars built here, where every
number is worked out by hand first.
"""
import datetime as dt
import os
import sys

import numpy as np

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import tester as T

D = os.path.join(os.path.dirname(os.path.abspath(__file__)), "sample_data")
T0 = 1_700_000_000.0


def mkbars(closes, opens=None, highs=None, lows=None, tf=60.0, t0=T0):
    c = np.asarray(closes, dtype="float64")
    o = np.asarray(opens if opens is not None else c, dtype="float64")
    return {"ts": t0 + tf * np.arange(c.size),
            "open": o,
            "high": np.asarray(highs, "float64") if highs is not None else np.maximum(o, c),
            "low": np.asarray(lows, "float64") if lows is not None else np.minimum(o, c),
            "close": c,
            "vol": np.ones(c.size)}


def rules(**kw):
    text = "\n".join(f"{k.replace('_', ' ')} = {v}" for k, v in kw.items())
    r, unknown = T.parse_rules(text)
    assert not unknown, unknown
    return r


# -- the rules file ----------------------------------------------------------
print("test_rules_are_read_as_written")
r, unknown = T.parse_rules("""
# a comment
capital = 50_000
Stop_Loss: 1.5%
long only = yes
max drawdown = 30
nonsense key = 4
just a line
""")
assert r["capital"] == 50000.0, r["capital"]
assert r["stop loss"] == 1.5, r["stop loss"]       # the % is dropped, not scaled
assert r["long only"] is True
assert r["max drawdown"] == 30.0                   # bare number means percent too
assert r["commission"] == 0.0, "an untouched rule must keep its default"
assert sorted(unknown) == ["just a line", "nonsense key"], unknown
print(f"  read 4 rules, kept 5 defaults, reported {len(unknown)} unknown lines")

for bad, why in (("capital = 0", "capital"), ("size = 0%", "size"),
                 ("stop loss = -1", "negative"), ("max drawdown = 140", "max drawdown"),
                 ("capital = plenty", "not a number"), ("long only = maybe", "yes or no")):
    try:
        T.parse_rules(bad)
    except T.StrategyError as exc:
        assert why.split()[0] in str(exc).lower(), (bad, exc)
    else:
        raise AssertionError(f"{bad!r} was accepted")
print("  six bad rules each refused with a reason, none silently ignored")


# -- the strategy file -------------------------------------------------------
print("test_a_strategy_file_must_offer_signal")
import tempfile
tmp = tempfile.mkdtemp()
good = os.path.join(tmp, "good.py")
open(good, "w").write("def signal(bars, pos):\n    return 1\n")
assert T.load_strategy(good)({"close": np.ones(3)}, 0) == 1
for text, want in (("x = 1\n", "no signal"),
                   ("import nosuchmodule_xyz\n", "failed to load"),
                   ("signal = 4\n", "no signal")):
    p = os.path.join(tmp, f"bad{hash(text) & 0xffff}.py")
    open(p, "w").write(text)
    try:
        T.load_strategy(p)
    except T.StrategyError as exc:
        assert want in str(exc), (text, exc)
    else:
        raise AssertionError(f"{text!r} was accepted as a strategy")
try:
    T.load_strategy(os.path.join(tmp, "absent.py"))
except T.StrategyError as exc:
    assert "no such file" in str(exc)
print("  a file with no signal(), one that will not import, and a missing one: all refused")


# -- no look-ahead -----------------------------------------------------------
print("test_a_strategy_never_sees_the_future")
closes = [10.0, 11, 12, 13, 14, 15, 16, 17]
bars = mkbars(closes)
seen = []


def probe(b, pos):
    seen.append((b["close"].size, float(b["close"][-1]), float(b["ts"][-1])))
    for k in T.BAR_KEYS:
        assert b[k].size == b["close"].size, k
    return None


T.run(bars, probe, rules())
assert len(seen) == len(closes) - 1, (len(seen), len(closes))
for k, (size, last, ts) in enumerate(seen):
    i = k + 1                              # the loop starts at the second bar
    assert size == i + 1, (k, size)
    assert last == closes[i], (k, last, closes[i])
    assert ts == bars["ts"][i], k
print(f"  {len(seen)} calls, each handed exactly the bars up to its own close and no more")


# -- the fill price ----------------------------------------------------------
print("test_a_signal_is_filled_at_the_next_open")
bars = mkbars(closes=[10.0, 20, 30, 40, 50], opens=[10.0, 19, 29, 39, 49])
calls = {"n": 0}


def once(b, pos):
    calls["n"] += 1
    return 1 if calls["n"] == 1 else (0 if pos else None)


res = T.run(bars, once, rules(capital=1000, size="100%"))
assert len(res.trades) == 1, res.trades
t = res.trades[0]
# the signal came on bar 1, so the entry is bar 2's open, not bar 1's close
assert t["entry"] == 29.0, t["entry"]
assert t["exit"] == 39.0, t["exit"]        # flat signal on bar 2, filled on bar 3
assert t["side"] == "long" and t["reason"] == "signal"
assert t["qty"] == 1000.0 / 29.0, t["qty"]
assert abs(t["pnl"] - (39.0 - 29.0) * t["qty"]) < 1e-9, t["pnl"]
print(f"  entry {t['entry']} is the next bar's open, not the signal bar's close {bars['close'][1]}")


# -- stops and targets -------------------------------------------------------
print("test_stops_and_targets_exit_at_their_own_price")
always_long = lambda b, pos: 1
# bar 2 dips to 98 and rises to 103: with a 1% stop and a 2% target, both are
# inside the bar, and the stop must win.
bars = mkbars(closes=[100.0, 100, 101, 101], opens=[100.0, 100, 100, 101],
              highs=[100.0, 100, 103, 101], lows=[100.0, 100, 98, 101])
res = T.run(bars, always_long, rules(capital=1000, size="100%",
                                     stop_loss="1%", take_profit="2%"))
assert res.trades[0]["reason"] == "stop", res.trades[0]
assert res.trades[0]["exit"] == 99.0, res.trades[0]["exit"]
assert abs(res.trades[0]["pnl_pct"] + 1.0) < 1e-9, res.trades[0]["pnl_pct"]
# the same bar without the dip takes the target
bars = mkbars(closes=[100.0, 100, 101, 101], opens=[100.0, 100, 100, 101],
              highs=[100.0, 100, 103, 101], lows=[100.0, 100, 100, 101])
res = T.run(bars, always_long, rules(capital=1000, size="100%",
                                     stop_loss="1%", take_profit="2%"))
assert res.trades[0]["reason"] == "target", res.trades[0]
assert res.trades[0]["exit"] == 102.0, res.trades[0]["exit"]
print("  stop filled at 99.00, target at 102.00; a bar holding both takes the stop")


# -- fees, slippage and sizing ----------------------------------------------
print("test_fees_and_slippage_come_off_the_trade")
bars = mkbars(closes=[100.0, 100, 110, 110], opens=[100.0, 100, 100, 110])
calls = {"n": 0}


def long_then_flat(b, pos):
    calls["n"] += 1
    return 1 if calls["n"] == 1 else (0 if pos else None)


res = T.run(bars, long_then_flat, rules(capital=1000, size="50%",
                                        commission="0.1%", slippage="0.5%"))
t = res.trades[0]
entry = 100.0 * 1.005                      # buying pays up
exit_ = 110.0 * 0.995                      # selling gets less
qty = 1000.0 * 0.5 / entry
fee = qty * (entry + exit_) * 0.001
assert abs(t["entry"] - entry) < 1e-12, (t["entry"], entry)
assert abs(t["exit"] - exit_) < 1e-12, (t["exit"], exit_)
assert abs(t["qty"] - qty) < 1e-12, (t["qty"], qty)
assert abs(t["fee"] - fee) < 1e-12, (t["fee"], fee)
assert abs(t["pnl"] - (qty * (exit_ - entry) - fee)) < 1e-12, t["pnl"]
assert abs(res.equity[-1] - (1000.0 + t["pnl"])) < 1e-9, res.equity[-1]
print(f"  slippage both ways and {fee:.4f} of commission, all off the P&L")

calls["n"] = 0
res = T.run(bars, long_then_flat, rules(capital=1000, size="4"))
assert res.trades[-1]["qty"] == 4.0, "a size with no % must mean a fixed quantity"
print("  size without a % is a fixed quantity")


# -- the risk rules stop the run --------------------------------------------
print("test_the_risk_rules_stop_the_run")
# a long that only ever loses
down = mkbars(closes=np.linspace(100.0, 50.0, 60))
res = T.run(down, always_long, rules(capital=1000, size="100%", max_drawdown="10%"))
assert "max drawdown" in res.note, res.note
assert res.trades[-1]["reason"] == "max drawdown", res.trades[-1]
after = res.equity[-1]
assert res.equity[-1] == res.trades[-1]["equity"], "equity must sit flat once halted"
assert np.all(res.equity[np.argmax(res.equity < 1000) + 1:] <= 1000.0)
print(f"  max drawdown halted it at bar {res.trades[-1]['bars'] + 1}, equity frozen at {after:,.2f}")

res = T.run(mkbars(closes=[100.0, 101, 100, 101, 100, 101, 100, 101]),
            lambda b, pos: 1 if pos == 0 else 0, rules(capital=1000, max_trades=2))
assert len(res.trades) == 2 and "max trades" in res.note, (len(res.trades), res.note)
print(f"  max trades stopped it after {len(res.trades)}")

res = T.run(mkbars(closes=[100.0, 99, 98, 97]), lambda b, pos: -1,
            rules(capital=1000, long_only="yes"))
assert not res.trades, "long only must refuse a short"
print("  long only refused the short and traded nothing")


# A fixed size does not shrink with the account, so a losing run takes the
# equity through zero.  That must stop at the bar that did it.
ruin = mkbars(closes=np.linspace(100.0, 1.0, 400))
res = T.run(ruin, always_long, rules(capital=1000, size="200"))
assert "wiped out" in res.note, res.note
assert res.trades[-1]["reason"] == "wiped out", res.trades[-1]["reason"]
hit = int(np.argmax(res.equity <= 0))
assert np.all(res.equity[hit:] == res.equity[-1]), "equity must sit still once broke"
assert res.equity[hit - 1] > 0, "it should stop on the first bar below zero, not before"
print(f"  a fixed size blew the account at bar {hit}; the run stopped there, "
      f"equity {res.equity[-1]:,.2f}")

# A percent size cannot get there: it scales with the equity, so it only ever
# approaches zero.  That is not a bug and must not be treated as ruin.
res = T.run(ruin, always_long, rules(capital=1000, size="100%"))
assert not res.note, res.note
assert 0 < res.equity[-1] < 1000, res.equity[-1]
print(f"  a percent size only scales down -- 1,000 to {res.equity[-1]:,.2f}, never broke")


# -- a strategy that misbehaves ---------------------------------------------
print("test_a_broken_strategy_is_reported_not_swallowed")
def raiser(b, pos):
    if b["close"].size > 3:
        raise ValueError("my own bug")
    return None


res = T.run(mkbars(closes=[1.0, 2, 3, 4, 5, 6]), raiser, rules())
assert "my own bug" in res.note and "bar 3" in res.note, res.note
res = T.run(mkbars(closes=[1.0, 2, 3, 4]), lambda b, pos: 7, rules())
assert "must be 1, -1, 0 or None" in res.note, res.note
print("  an exception and a bad return value each name the bar they happened on")


print("test_a_run_can_be_stopped")
seen = []


def say_stop(i, n):
    seen.append(i)
    return False                           # stop at the first progress call


big = mkbars(closes=100.0 + np.cumsum(np.random.default_rng(3).normal(0, 0.1, 200_000)))
res = T.run(big, always_long, rules(capital=1000, size="100%"), progress=say_stop)
assert "cancelled" in res.note, res.note
assert res.bars == 200_000 and res.equity.size == 200_000
assert np.isfinite(res.equity).all(), "a cancelled run still needs a whole curve"
assert len(seen) == 1, seen
assert seen[0] == T.PROGRESS_EVERY, seen
print(f"  a run that answers False stops at bar {seen[0]:,} with a full equity curve")

ticks = []
res = T.run(big, always_long, rules(capital=1000, size="100%"),
            progress=lambda i, n: ticks.append((i, n)))
assert not res.note, res.note
assert ticks and ticks[-1][1] == 200_000, ticks[-1:]
print(f"  and one that does not is called {len(ticks)} times and runs to the end")


# -- an open trade at the end ------------------------------------------------
print("test_an_open_trade_is_closed_at_the_last_bar")
res = T.run(mkbars(closes=[100.0, 101, 102, 103]), always_long,
            rules(capital=1000, size="100%"))
assert len(res.trades) == 1 and res.trades[-1]["reason"] == "end", res.trades
assert res.trades[-1]["exit"] == 103.0, res.trades[-1]["exit"]
print("  the last bar closed the open position at 103.00")


# -- the metrics -------------------------------------------------------------
print("test_metrics_match_the_arithmetic")
# six trades worked out by hand:
#   pnl        100  -50  200  -50  -25   75
#   won          Y    N    Y    N    N    Y   -> 3 of 6, win rate 50%
#   avg win    (100+200+75)/3 = 125
#   avg loss   (50+50+25)/3   = 41.666...
#   EV         0.5*125 - 0.5*41.666... = 41.666...
#   streaks    longest win run 1, longest loss run 2
pnls = [100.0, -50, 200, -50, -25, 75]
hours = [9, 3, 9, 3, 14, 10]               # UTC hour each trade closed in
res = T.Result({"capital": 1000.0})
res.trades = [{"pnl": p, "fee": 1.0,
               "exit_ts": T0 - (T0 % 86400) + h * 3600}
              for p, h in zip(pnls, hours)]
res.ts = T0 + 60.0 * np.arange(7)
res.equity = np.array([1000.0, 1100, 1050, 1250, 1200, 1175, 1250])
m = T.metrics(res)
assert m["trades"] == 6 and m["wins"] == 3 and m["losses"] == 3
assert m["win_rate"] == 50.0, m["win_rate"]
assert m["avg_win"] == 125.0, m["avg_win"]
assert abs(m["avg_loss"] - 125.0 / 3) < 1e-12, m["avg_loss"]
assert abs(m["expected_value"] - (0.5 * 125.0 - 0.5 * 125.0 / 3)) < 1e-12, m["expected_value"]
assert abs(m["expected_value"] - np.mean(pnls)) < 1e-12, "EV must equal the mean trade"
assert m["net_pnl"] == 250.0, m["net_pnl"]
assert m["fees"] == 6.0, m["fees"]
assert m["win_streak"] == 1 and m["loss_streak"] == 2, (m["win_streak"], m["loss_streak"])
# equity peaks 1250 at index 3, bottoms 1175 at index 5: 75 off 1250 is 6%
assert abs(m["max_dd_pct"] - 6.0) < 1e-12, m["max_dd_pct"]
assert m["max_dd_abs"] == 75.0, m["max_dd_abs"]
# under water from index 4 to 5, back at the peak on index 6: three bars of 60s
assert m["dd_seconds"] == 180.0, m["dd_seconds"]
assert m["dd_recovered"] is True
assert m["final_equity"] == 1250.0 and m["return_pct"] == 25.0

# A trade that came out at exactly zero is neither a win nor a loss, so it
# breaks a losing run rather than extending it.  The streak used to be the
# longest run of "not a win", so -5, 0, -5 said three -- longer than the two
# losses printed above it, and wrong twice over, because the two losses are
# not even consecutive.
flat = T.Result({"capital": 1000.0})
flat.trades = [{"pnl": q, "fee": 0.0, "exit_ts": T0} for q in (-5.0, 0.0, -5.0)]
flat.ts = T0 + 60.0 * np.arange(4)
flat.equity = np.full(4, 1000.0)
fm = T.metrics(flat)
assert (fm["trades"], fm["wins"], fm["losses"]) == (3, 0, 2), fm
assert fm["loss_streak"] == 1, fm["loss_streak"]
assert fm["win_streak"] == 0, fm["win_streak"]
# three losses in a row is a streak of three, so the count still works
flat.trades = [{"pnl": -5.0, "fee": 0.0, "exit_ts": T0} for _ in range(3)]
assert T.metrics(flat)["loss_streak"] == 3
print("  a break-even trade counts as neither, and breaks a losing run")

# _longest_run reads the change points rather than walking the array (0.005 s
# against 0.186 s on a 3.7 M-bar drawdown mask).  Check it against the plain
# definition, which is what it replaced, on random masks.
rng = np.random.default_rng(2)
for _ in range(300):
    mask = rng.random(int(rng.integers(0, 60))) < rng.random()
    best = best_at = at = run = 0
    for k, x in enumerate(mask):
        run = run + 1 if x else 0
        if run == 1:
            at = k
        if run > best:
            best, best_at = run, at
    assert T._longest_run(mask) == (best, best_at), mask.astype(int).tolist()
print("  longest-run agrees with the plain definition on 300 random masks")
# two winners closed in the 09:00 hour, one in 10:00: 09 wins, 2 of 3 is 67%
assert m["win_hour"] == 9 and abs(m["win_hour_share"] - 200.0 / 3) < 1e-9, m["win_hour"]
assert m["loss_hour"] == 3 and abs(m["loss_hour_share"] - 200.0 / 3) < 1e-9, m["loss_hour"]
print("  win rate, EV, avg win and loss, streaks, drawdown depth and duration, "
      "and both hour buckets all match")

rows = dict(T.report_rows(m))
assert "50.0%" in rows["Win rate"] and "09:00-09:59 UTC" in rows["Winning trade period"]
assert "3m" == rows["Drawdown duration"], rows["Drawdown duration"]
print(f"  and read as: {rows['Expected value']} / {rows['Winning trade period']}")


# -- Sharpe, with no risk-free rate -----------------------------------------
print("test_sharpe_is_annualised_and_has_no_risk_free_rate")
r = np.array([0.02, 0.0, 0.02, 0.0, 0.02, 0.0])
eq = 1000.0 * np.concatenate(([1.0], np.cumprod(1.0 + r)))
res = T.Result({"capital": 1000.0})
res.ts = T0 + 86400.0 * np.arange(eq.size)       # daily bars
res.equity = eq
want = r.mean() / r.std(ddof=1) * np.sqrt(T.YEAR / 86400.0)
got = T.metrics(res)["sharpe"]
assert abs(got - want) < 1e-9, (got, want)
# the same returns on minute bars must annualise to a far bigger number
res.ts = T0 + 60.0 * np.arange(eq.size)
fast = T.metrics(res)["sharpe"]
assert abs(fast / got - np.sqrt(86400.0 / 60.0)) < 1e-9, (fast, got)
# a flat curve has no deviation to divide by, and must not pretend otherwise
res.equity = np.full(eq.size, 1000.0)
assert not np.isfinite(T.metrics(res)["sharpe"]), "a flat curve must give no Sharpe"
print(f"  {got:.2f} on daily bars, {fast:.2f} on minute bars, nothing on a flat curve")


# -- the files the user downloads -------------------------------------------
print("test_the_saved_files_say_what_happened")
res = T.run(mkbars(closes=[100.0, 101, 99, 103, 98, 104]),
            lambda b, pos: 1 if pos == 0 else 0, rules(capital=1000))
log = T.trade_csv(res)
lines = log.strip().splitlines()
assert lines[0].startswith("no,side,entry_time,exit_time")
assert len(lines) == len(res.trades) + 1, (len(lines), len(res.trades))
assert "1970" not in log and "2023-11-14" in log, "times must be real UTC stamps"
curve = T.equity_csv(res)
assert curve.startswith("time,equity\n")
assert len(curve.strip().splitlines()) == res.ts.size + 1
assert len(T.equity_csv(res, every=3).strip().splitlines()) == (res.ts.size + 2) // 3 + 1
# The UI writes the rows straight to the file rather than building the whole
# CSV first: on a 3,700,000-bar curve that is 2.79 s and 10 MB against 7.42 s
# and 424 MB, on the window's own thread.  Both must say the same thing.
import types
assert isinstance(T.trade_rows(res), types.GeneratorType)
assert isinstance(T.equity_rows(res), types.GeneratorType)
assert "".join(T.trade_rows(res)) == log
assert "".join(T.equity_rows(res)) == curve
assert "".join(T.equity_rows(res, every=3)) == T.equity_csv(res, every=3)
# and the block formatter must give the same stamp the per-row one did
assert T._stamps([T0, T0 + 0.9, 0.0, -86400.0]) == [
    dt.datetime.fromtimestamp(float(x), dt.timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
    for x in (T0, T0 + 0.9, 0.0, -86400.0)]
print(f"  {len(lines) - 1} trades and {res.ts.size} equity rows, with UTC times")


# -- on the real sample data -------------------------------------------------
print("test_it_runs_on_the_sample_markets")
from engine import Feed
strategy = T.load_strategy(os.path.join(os.path.dirname(os.path.abspath(__file__)),
                                     "strategies", "sma_cross.py"))
rule_text = open(os.path.join(os.path.dirname(os.path.abspath(__file__)),
                              "strategies", "rules.txt")).read()
rr, unknown = T.parse_rules(rule_text)
assert not unknown, unknown
for name, tf in (("EURUSD_ticks.csv", 60.0), ("RELIANCE_daily.csv", 86400.0),
                 ("NIFTY_1min.parquet", 300.0)):
    feed = Feed(os.path.join(D, name), tf=tf)
    before = feed.count
    res = T.run(feed.all_bars(), strategy, rr)
    assert feed.count == before, "a run must not move the replay's cursor"
    assert res.equity.size == res.bars
    assert np.isfinite(res.equity).all(), "a hole in the equity curve"
    m = T.metrics(res)
    assert m["trades"] == len(res.trades)
    assert 0.0 <= m["win_rate"] <= 100.0
    assert 0.0 <= m["max_dd_pct"] <= 100.0
    rate = res.bars / res.seconds if res.seconds else float("inf")
    print(f"  {name:22s} {res.bars:>7,} bars  {m['trades']:>4,} trades  "
          f"win {m['win_rate']:4.1f}%  dd {m['max_dd_pct']:5.2f}%  "
          f"{rate:>9,.0f} bars/s")

print("\nall checks passed")
