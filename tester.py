"""Runs a strategy over a market's bars and reports what it did.

Three deliberately small pieces:

- the strategy is a Python file holding one function, `signal`;
- the rules are `key = value` lines, typed or in a file;
- the run is one pass over the bars in time order.  A signal on a bar is
  filled at the *next* bar's open, so a strategy cannot trade on a price it
  would not have known yet.

Nothing here imports Qt, so the whole thing runs and is tested without a
screen.  `python tester.py STRATEGY.py DATA [TIMEFRAME-SECONDS]
[--rules RULES.txt]` prints the report; `-h` spells the arguments out.
"""
import datetime as dt
import importlib.util
import os
import sys

import numpy as np

BAR_KEYS = ("ts", "open", "high", "low", "close", "vol")
YEAR = 365.2425 * 24 * 3600.0
PROGRESS_EVERY = 1 << 16

# Every rule, its default, and what it means.  The UI shows this table, so the
# list here is the only place a rule is described.
RULES = (
    ("capital", 100_000.0, "Starting equity."),
    ("size", "100%", "Per trade: a percent of equity, or a fixed quantity."),
    ("stop loss", 0.0, "Percent from entry. 0 is none."),
    ("take profit", 0.0, "Percent from entry. 0 is none."),
    ("max drawdown", 0.0, "Percent. Trading stops for good when breached. 0 is none."),
    ("commission", 0.0, "Percent of the traded value, each side."),
    ("slippage", 0.0, "Percent of the price, each side, always against you."),
    ("long only", False, "Refuse short signals."),
    ("max trades", 0.0, "Stop after this many trades. 0 is no limit."),
)
DEFAULTS = {k: v for k, v, _ in RULES}


class StrategyError(Exception):
    """Anything wrong with the user's own file, said in words they can act on."""


def load_strategy(path):
    """Import a strategy file and hand back its `signal` function.

    The file is ordinary Python and runs with this program's privileges, the
    same as every other backtester: only open a file you wrote or trust.
    """
    path = os.path.abspath(path)
    if not os.path.isfile(path):
        raise StrategyError(f"no such file: {path}")
    spec = importlib.util.spec_from_file_location("user_strategy", path)
    if spec is None or spec.loader is None:
        raise StrategyError(f"{os.path.basename(path)} is not an importable Python file")
    mod = importlib.util.module_from_spec(spec)
    try:
        spec.loader.exec_module(mod)
    except Exception as exc:
        raise StrategyError(f"{os.path.basename(path)} failed to load: "
                            f"{type(exc).__name__}: {exc}") from exc
    fn = getattr(mod, "signal", None)
    if not callable(fn):
        raise StrategyError(
            f"{os.path.basename(path)} has no signal(bars, pos) function.\n\n"
            "A strategy file needs one:\n\n"
            "    def signal(bars, pos):\n"
            "        return 1 if bars['close'][-1] > bars['close'][-20:].mean() else 0")
    return fn


def _pct(text, key):
    """A rule value as a plain number.  A trailing % is dropped, not scaled."""
    s = str(text).strip().rstrip("%").replace(",", "").replace("_", "")
    try:
        return float(s)
    except ValueError:
        raise StrategyError(f"rule '{key}': {text!r} is not a number") from None


def _flag(text, key):
    s = str(text).strip().lower()
    if s in ("yes", "true", "on", "1", "y"):
        return True
    if s in ("no", "false", "off", "0", "n", ""):
        return False
    raise StrategyError(f"rule '{key}': {text!r} is not yes or no")


def parse_rules(text):
    """Read `key = value` lines.  Returns (rules, unknown keys).

    Spaces and underscores in a key are the same thing, case does not matter,
    `:` works as well as `=`, and anything after a # is a comment.  An unknown
    key is handed back rather than ignored: a typo in a stop loss must not pass
    quietly.
    """
    out = dict(DEFAULTS)
    unknown = []
    for raw in (text or "").splitlines():
        line = raw.split("#", 1)[0].strip()
        if not line:
            continue
        for sep in ("=", ":"):
            if sep in line:
                key, val = line.split(sep, 1)
                break
        else:
            unknown.append(line)
            continue
        key = " ".join(key.replace("_", " ").lower().split())
        if key not in DEFAULTS:
            unknown.append(key)
            continue
        out[key] = val.strip()
    for key, default, _ in RULES:
        if out[key] is default:
            continue                       # untouched, keep the typed default
        if isinstance(default, bool):
            out[key] = _flag(out[key], key)
        elif isinstance(default, float):
            out[key] = _pct(out[key], key)
    if out["capital"] <= 0:
        raise StrategyError("rule 'capital': must be above zero")
    if _pct(out["size"], "size") <= 0:
        raise StrategyError("rule 'size': must be above zero")
    for key in ("stop loss", "take profit", "commission", "slippage", "max trades"):
        if out[key] < 0:
            raise StrategyError(f"rule '{key}': must not be negative")
    if not 0 <= out["max drawdown"] <= 100:
        raise StrategyError("rule 'max drawdown': must be a percent between 0 and 100")
    return out, unknown


class Result:
    """What a run produced: the trades, the equity curve, and why it stopped."""

    def __init__(self, rules):
        self.rules = rules
        self.trades = []          # dicts, oldest first
        self.ts = np.empty(0)     # one timestamp a bar
        self.equity = np.empty(0)  # equity at each bar's close
        self.note = ""            # why the run stopped early, if it did
        self.bars = 0
        self.seconds = 0.0        # how long the run took
        self.tf = 0.0             # the timeframe it ran on, for the chart markers
        self.market = ""
        self.strategy = ""

    @property
    def ok(self):
        return bool(self.trades)


def run(bars, signal, rules, progress=None):
    """One pass over `bars`, filling each signal at the next bar's open.

    `progress(done, total)` is called every PROGRESS_EVERY bars; if it answers
    False the run stops there and says so.

    `signal(bars, pos)` is handed the bars up to and including the one that has
    just closed -- numpy views, so the call costs nothing to make -- and the
    position it is in: -1 short, 0 flat, 1 long.  It returns the position it
    wants (1, -1 or 0), or None to leave things alone.

    shortcut: one market, one timeframe, one position at a time, and the loop
    is Python at about 300,000 bars a second.  A 1 TB tick file is minutes of
    waiting at 1m bars and hours at 1s; raise the timeframe, or move the loop
    into numpy for the vectorisable case, if that becomes the complaint.
    """
    import time
    t0 = time.perf_counter()
    res = Result(rules)
    cols = {k: np.asarray(bars[k], dtype="float64") for k in BAR_KEYS}
    ts, op, hi, lo, cl, vl = (cols["ts"], cols["open"], cols["high"],
                              cols["low"], cols["close"], cols["vol"])
    n = ts.size
    res.bars = n
    res.ts, res.equity = ts, np.empty(n)
    if n < 2:
        res.equity = np.full(n, float(rules["capital"]))
        res.note = "needs at least two bars"
        return res

    size, pct_size = str(rules["size"]).strip(), str(rules["size"]).strip().endswith("%")
    size = _pct(size, "size")
    sl, tp = rules["stop loss"] / 100.0, rules["take profit"] / 100.0
    comm, slip = rules["commission"] / 100.0, rules["slippage"] / 100.0
    max_dd, long_only = rules["max drawdown"], rules["long only"]
    max_trades = int(rules["max trades"])

    realized = float(rules["capital"])
    peak = realized
    pos = qty = 0.0
    entry = entry_ts = stop = target = 0.0
    entry_i = 0
    pending = None
    halted = ""
    trades = res.trades

    def fill(px, side):
        """What you actually get, with the slippage always against you."""
        return px * (1.0 + slip) if side > 0 else px * (1.0 - slip)

    def close_at(px, i, why):
        nonlocal realized, pos, qty
        px = fill(px, -pos)
        fee = qty * (entry + px) * comm
        pnl = pos * qty * (px - entry) - fee
        realized += pnl
        trades.append({
            "side": "long" if pos > 0 else "short",
            "entry_ts": entry_ts, "exit_ts": float(ts[i]),
            "entry": entry, "exit": px, "qty": qty,
            "pnl": pnl, "fee": fee,
            "pnl_pct": 100.0 * pos * (px - entry) / entry if entry else 0.0,
            "bars": i - entry_i, "reason": why, "equity": realized,
            "entry_i": entry_i, "exit_i": i,
        })
        pos = qty = 0.0

    def open_at(px, i, side):
        nonlocal pos, qty, entry, entry_ts, entry_i, stop, target
        px = fill(px, side)
        if px <= 0:
            return
        want = (realized * size / 100.0 / px) if pct_size else size
        if want <= 0 or not np.isfinite(want):
            return
        pos, qty, entry, entry_ts, entry_i = float(side), want, px, float(ts[i]), i
        stop = entry * (1.0 - side * sl) if sl else 0.0
        target = entry * (1.0 + side * tp) if tp else 0.0

    for i in range(1, n):
        px_open = op[i]
        # 1. yesterday's decision, at today's open
        if pending is not None and pending != pos:
            if pos:
                close_at(px_open, i, "signal")
            if pending and not halted:
                open_at(px_open, i, pending)
            pending = None
        # 2. the bar plays out.  Both levels hit in one bar: assume the stop
        #    went first -- the bar does not say, and the other way flatters.
        if pos:
            if stop and (lo[i] <= stop if pos > 0 else hi[i] >= stop):
                close_at(stop, i, "stop")
            elif target and (hi[i] >= target if pos > 0 else lo[i] <= target):
                close_at(target, i, "target")
        # 3. mark the book
        eq = realized + (pos * qty * (fill(cl[i], -pos) - entry) if pos else 0.0)
        res.equity[i] = eq
        peak = max(peak, eq)
        # Broke is broke.  A fixed size does not shrink with the account, so a
        # losing run takes the equity straight through zero and on down, which
        # no broker would allow; stop at the bar that did it.  A percent size
        # cannot get here -- it scales with the equity, so it only ever
        # approaches zero (measured: 1,000 down to 10.05, still trading).  Use
        # the max drawdown rule to stop a run that is merely bleeding.
        if eq <= 0:
            if pos:
                close_at(cl[i], i, "wiped out")
            halted = f"stopped at bar {i:,}: the account was wiped out"
            res.equity[i:] = realized
            break
        if max_dd and peak > 0 and 100.0 * (peak - eq) / peak >= max_dd:
            if pos:
                close_at(cl[i], i, "max drawdown")
            halted = f"stopped at bar {i:,}: the max drawdown rule of {max_dd:g}% was hit"
            res.equity[i:] = realized
            break
        if max_trades and len(trades) >= max_trades:
            if pos:
                close_at(cl[i], i, "max trades")
            halted = f"stopped at bar {i:,}: the max trades rule of {max_trades:,} was reached"
            res.equity[i:] = realized
            break
        # 4. ask the strategy, with no sight of anything past this bar
        try:
            j = i + 1
            # Slices, not copies, and a literal rather than a comprehension:
            # 0.93 us a bar against 1.21.  A fresh dict each bar, so a strategy
            # that keeps what it was handed keeps the past, not a live view.
            want = signal({"ts": ts[:j], "open": op[:j], "high": hi[:j],
                           "low": lo[:j], "close": cl[:j], "vol": vl[:j]},
                          int(pos))
        except Exception as exc:
            halted = (f"the strategy raised at bar {i:,} "
                      f"({dt.datetime.fromtimestamp(float(ts[i]), dt.timezone.utc):%Y-%m-%d %H:%M}): "
                      f"{type(exc).__name__}: {exc}")
            res.equity[i:] = eq
            break
        if want is not None:
            want = int(want)
            if want not in (-1, 0, 1):
                halted = f"the strategy returned {want} at bar {i:,}; it must be 1, -1, 0 or None"
                res.equity[i:] = eq
                break
            if want < 0 and long_only:
                want = 0
            if want != pos:
                pending = want
        if progress is not None and i % PROGRESS_EVERY == 0:
            # A progress call that answers False stops the run.  Without it,
            # closing the window waits for the loop: the pool's threads are not
            # daemons, so Python joins them on the way out.
            if progress(i, n) is False:
                halted = f"stopped at bar {i:,}: cancelled"
                res.equity[i:] = eq
                break

    else:
        if pos:                           # the file ran out while in a trade
            close_at(cl[n - 1], n - 1, "end")
            res.equity[n - 1] = realized

    res.equity[0] = float(rules["capital"])
    res.note = halted
    res.seconds = time.perf_counter() - t0
    return res


def _hour_mode(stamps):
    """The UTC hour of day that holds the most of these, and its share."""
    if not len(stamps):
        return None, 0.0
    h = (np.asarray(stamps, dtype="int64") // 3600) % 24
    counts = np.bincount(h, minlength=24)
    best = int(counts.argmax())
    return best, 100.0 * counts[best] / len(stamps)


def _longest_run(flags):
    """Length of the longest True run, and where it starts.

    Off the change points rather than one element at a time: the drawdown mask
    is as long as the run, and on 3,700,000 bars that is 0.005 s against
    0.186 s for the same answer.  argmax keeps the first of equal runs, which
    is what the loop did.
    """
    f = np.asarray(flags, dtype=bool)
    if not f.size or not f.any():
        return 0, 0
    edge = np.flatnonzero(np.diff(np.concatenate(([False], f, [False]))))
    starts, ends = edge[::2], edge[1::2]
    k = int((ends - starts).argmax())
    return int(ends[k] - starts[k]), int(starts[k])


def metrics(res):
    """Plain numbers from a run.  The UI formats them; the tests check them."""
    t = res.trades
    pnl = np.array([x["pnl"] for x in t]) if t else np.empty(0)
    wins, losses = pnl[pnl > 0], pnl[pnl < 0]
    n = pnl.size
    rate = wins.size / n if n else 0.0
    avg_win = float(wins.mean()) if wins.size else 0.0
    avg_loss = float(-losses.mean()) if losses.size else 0.0
    capital = float(res.rules["capital"])
    eq = res.equity

    m = {
        "trades": n,
        "wins": int(wins.size),
        "losses": int(losses.size),
        "win_rate": 100.0 * rate,
        # the textbook form: what one more trade is worth on average
        "expected_value": rate * avg_win - (1.0 - rate) * avg_loss,
        "avg_win": avg_win,
        "avg_loss": avg_loss,
        "net_pnl": float(pnl.sum()) if n else 0.0,
        "return_pct": 100.0 * (eq[-1] - capital) / capital if eq.size else 0.0,
        "fees": float(sum(x["fee"] for x in t)),
        "final_equity": float(eq[-1]) if eq.size else capital,
    }

    # Sharpe on the equity curve's own returns, annualised by the bar spacing.
    # No risk-free rate, as asked: this is excess-of-nothing.
    m["sharpe"] = float("nan")
    if eq.size > 2:
        base = eq[:-1]
        r = np.diff(eq)[base > 0] / base[base > 0]
        if r.size > 1:
            sd = r.std(ddof=1)
            gap = float(np.median(np.diff(res.ts))) if res.ts.size > 1 else 0.0
            if sd > 0 and gap > 0:
                m["sharpe"] = float(r.mean() / sd * np.sqrt(YEAR / gap))

    # The same test the wins and losses counts use.  The streak used to be the
    # longest run of "not a win", so a trade that came out at exactly zero was
    # in neither count yet still extended the losing streak: three trades of
    # -5, 0, -5 reported 2 losses and a losing streak of 3.
    exits = np.array([x["exit_ts"] for x in t]) if t else np.empty(0)
    won, lost = pnl > 0, pnl < 0
    m["win_hour"], m["win_hour_share"] = _hour_mode(exits[won])
    m["loss_hour"], m["loss_hour_share"] = _hour_mode(exits[lost])

    # Drawdown: deepest fall from a peak, and the longest wait to get back.
    m["max_dd_pct"] = m["max_dd_abs"] = 0.0
    m["dd_seconds"] = 0.0
    m["dd_recovered"] = True
    if eq.size:
        peak = np.maximum.accumulate(eq)
        drop = peak - eq
        k = int(drop.argmax())
        m["max_dd_abs"] = float(drop[k])
        m["max_dd_pct"] = 100.0 * float(drop[k] / peak[k]) if peak[k] > 0 else 0.0
        under = eq < peak
        span, at = _longest_run(under)
        if span:
            end = min(at + span, res.ts.size - 1)
            m["dd_seconds"] = float(res.ts[end] - res.ts[max(0, at - 1)])
            m["dd_recovered"] = bool(at + span < eq.size)

    m["win_streak"], _ = _longest_run(won)
    m["loss_streak"], _ = _longest_run(lost)
    return m


def fmt_span(sec):
    """A duration a person reads at a glance."""
    sec = float(sec)
    if sec <= 0:
        return "none"
    d, rem = divmod(int(sec), 86400)
    h, rem = divmod(rem, 3600)
    mi = rem // 60
    if d:
        return f"{d:,}d {h}h"
    if h:
        return f"{h}h {mi}m"
    return f"{mi}m" if mi else f"{int(sec)}s"


def _hour(h, share, what):
    if h is None:
        return f"no {what} trades"
    return f"{h:02d}:00-{h:02d}:59 UTC  ({share:.0f}% of them)"


def report_rows(m):
    """[(label, text)] in the order a person wants to read them."""
    dd = fmt_span(m["dd_seconds"])
    if m["dd_seconds"] > 0 and not m["dd_recovered"]:
        dd += "  (never recovered)"
    return [
        ("Trades", f"{m['trades']:,}   ({m['wins']:,} won, {m['losses']:,} lost)"),
        ("Win rate", f"{m['win_rate']:.1f}%"),
        ("Expected value", f"{m['expected_value']:,.2f} per trade"),
        ("Average win", f"{m['avg_win']:,.2f}"),
        ("Average loss", f"{m['avg_loss']:,.2f}"),
        ("Net profit", f"{m['net_pnl']:,.2f}   ({m['return_pct']:+.2f}%)"),
        ("Fees paid", f"{m['fees']:,.2f}"),
        ("Final equity", f"{m['final_equity']:,.2f}"),
        ("Sharpe ratio", "--" if not np.isfinite(m["sharpe"]) else f"{m['sharpe']:.2f}  annualised"),
        ("Winning trade period", _hour(m["win_hour"], m["win_hour_share"], "winning")),
        ("Losing trade period", _hour(m["loss_hour"], m["loss_hour_share"], "losing")),
        ("Max drawdown", f"{m['max_dd_pct']:.2f}%   ({m['max_dd_abs']:,.2f})"),
        ("Drawdown duration", dd),
        ("Winning streak", f"{m['win_streak']:,} trades"),
        ("Losing streak", f"{m['loss_streak']:,} trades"),
    ]


BLOCK = 1 << 16          # rows whose stamps are formatted in one go


def _stamps(ts):
    """UTC stamps for a block of epoch seconds, formatted all at once.

    datetime.fromtimestamp().strftime() costs about 2 us a row, which was most
    of what saving a long curve cost.  Measured on a 3,700,000-bar equity
    curve, writing the same 118 MB file:

        the whole CSV as one string   7.42 s   +424 MB
        a block at a time, with this  2.79 s    +10 MB

    so the rows are yielded rather than collected, and the caller writelines
    them straight to the file.
    """
    # floor, not the cast's own truncation towards zero: that put a negative
    # fractional second a second late (-0.5 read as 1970-01-01 00:00:00 where
    # strftime says 1969-12-31 23:59:59).  One pass a block, and the stamps
    # then match the old per-row formula on every input.
    return [s.replace("T", " ") for s in
            np.floor(np.asarray(ts, dtype="float64")).astype("datetime64[s]").astype(str)]


def trade_rows(res):
    """The trade log, oldest first, times in UTC, a row at a time."""
    yield ("no,side,entry_time,exit_time,entry,exit,quantity,pnl,pnl_pct,"
           "fee,bars_held,exit_reason,equity_after\n")
    trades = res.trades
    for a in range(0, len(trades), BLOCK):
        block = trades[a:a + BLOCK]
        ins = _stamps([x["entry_ts"] for x in block])
        outs = _stamps([x["exit_ts"] for x in block])
        for k, (t, into, outof) in enumerate(zip(block, ins, outs), a + 1):
            yield (f"{k},{t['side']},{into},{outof},"
                   f"{t['entry']:.10g},{t['exit']:.10g},{t['qty']:.10g},{t['pnl']:.10g},"
                   f"{t['pnl_pct']:.6g},{t['fee']:.10g},{t['bars']},{t['reason']},"
                   f"{t['equity']:.10g}\n")


def equity_rows(res, every=1):
    """The equity curve, one row a bar.  `every` thins it for a huge run."""
    yield "time,equity\n"
    every = max(1, int(every))
    ts, eq = res.ts[::every], res.equity[::every]
    for a in range(0, ts.size, BLOCK):
        b = min(a + BLOCK, ts.size)
        for stamp, v in zip(_stamps(ts[a:b]), eq[a:b]):
            yield f"{stamp},{v:.10g}\n"


def trade_csv(res):
    """The whole trade log as one string.  The UI streams trade_rows instead."""
    return "".join(trade_rows(res))


def equity_csv(res, every=1):
    """The whole equity curve as one string.  The UI streams equity_rows."""
    return "".join(equity_rows(res, every))


def main(argv):
    """python tester.py STRATEGY.py DATA [TIMEFRAME-SECONDS] [--rules RULES.txt]

    The UI is the usual way in; this is for checking a strategy without one.
    Guessing which path was the rules file and which the data got it wrong, so
    the rules are a named option and the two positional paths are in order.
    """
    args, rules_text = [], ""
    it = iter(argv[1:])
    for a in it:
        if a in ("--rules", "-r"):
            try:
                rules_text = open(next(it), encoding="utf-8").read()
            except StopIteration:
                print("--rules needs a file")
                return 2
        elif a in ("-h", "--help"):
            print(main.__doc__)
            return 0
        else:
            args.append(a)
    if len(args) < 2:
        print(main.__doc__)
        return 2
    strategy_path, data = args[0], args[1]
    tf = float(args[2]) if len(args) > 2 else 60.0

    from engine import Feed
    rules, unknown = parse_rules(rules_text)
    if unknown:
        print("not rules, ignored:", ", ".join(unknown))
    feed = Feed(data, tf=tf)
    res = run(feed.all_bars(), load_strategy(strategy_path), rules,
              progress=lambda i, n: print(f"  {i:,} of {n:,} bars", end="\r", flush=True))
    res.tf, res.market = tf, feed.name
    print(" " * 40)                        # wipe the progress line and move on
    print(f"{res.market}  {res.bars:,} bars  run in {res.seconds:.2f}s "
          f"({res.bars / max(res.seconds, 1e-9):,.0f} bars/s)")
    if res.note:
        print(f"  {res.note}")
    for label, text in report_rows(metrics(res)):
        print(f"  {label:<22} {text}")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
