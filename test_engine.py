"""Self-check: python test_engine.py   (needs sample_data/, run make_samples.py first)"""
import os
import numpy as np
import pandas as pd

import loader
from loader import Source, map_columns, mapped, cache_dir
from engine import Feed, Clock, BAR_KEYS

D = os.path.join(os.path.dirname(os.path.abspath(__file__)), "sample_data")
EXPECT = {
    "EURUSD_ticks.csv":   ("tick", {"bid", "ask", "close", "vol"}),
    "BTCUSD_ticks.csv":   ("tick", {"bid", "ask", "vol"}),
    "NIFTY_1min.parquet": ("ohlc", {"open", "high", "low", "close", "vol"}),
    "RELIANCE_daily.csv": ("ohlc", {"open", "high", "low", "close", "vol"}),
}


def test_column_mapping():
    assert map_columns(["<DATE>", "<TIME>", "<BID>", "<ASK>"])[0] == "tick"
    assert map_columns(["Date", "Open", "High", "Low", "Close", "Volume"])[0] == "ohlc"
    # separate date + time columns must be combined, not treated as the whole clock
    assert map_columns(["Date", "Time", "Open", "High", "Low", "Close"])[1] == ("Date", "Time")
    assert map_columns(["timestamp", "price"])[0] == "tick"
    try:
        map_columns(["foo", "bar"])
    except ValueError:
        pass
    else:
        raise AssertionError("expected ValueError for unrecognised columns")


def test_sources():
    for fn, (kind, roles) in EXPECT.items():
        s = Source(os.path.join(D, fn))
        assert s.kind == kind, (fn, s.kind, kind)
        assert roles <= set(s.cols), (fn, sorted(s.cols))
        ts = np.concatenate([b["ts"] for b in s.batches()])
        assert (np.diff(ts) >= 0).all(), f"{fn}: timestamps not sorted"
        years = pd.to_datetime(ts[[0, -1]], unit="s").year
        assert ((years >= 2010) & (years <= 2030)).all(), f"{fn}: bad epoch {years.tolist()}"
        print(f"  {fn:22s} {s.kind:5s} {ts.size:>8,} rows  "
              f"{pd.to_datetime(ts[0], unit='s')} -> {pd.to_datetime(ts[-1], unit='s')}")


def test_cache_matches_the_file():
    """The memory-mapped cache must hold exactly what the parser produced."""
    path = os.path.join(D, "NIFTY_1min.parquet")
    want = {}
    for b in Source(path).batches():
        for k, v in b.items():
            want.setdefault(k, []).append(v)
    want = {k: np.concatenate(v) for k, v in want.items()}
    meta, cols = mapped(path)
    assert meta["rows"] == want["ts"].size, (meta["rows"], want["ts"].size)
    for k, v in want.items():
        assert np.allclose(cols[k], v, equal_nan=True), k
    assert np.isfinite(cols["price"]).all(), "price column must be gap-free"
    # second open must reuse the cache, not rebuild it
    d = cache_dir(path)
    stamp = os.path.getmtime(os.path.join(d, "meta.json"))
    mapped(path)
    assert os.path.getmtime(os.path.join(d, "meta.json")) == stamp, "cache rebuilt needlessly"
    print(f"  cache: {meta['rows']:,} rows x {len(meta['keys'])} columns, reused on reopen")


def test_column_empty_in_the_first_block():
    """An MT5 forex tick export leaves <LAST> and <VOLUME> empty for a long run.

    The CSV reader types each column from the first block alone, so those came
    out as null and the first real value further in killed the load with
    "CSV conversion error to null: invalid value '119.429'".
    """
    import shutil
    import tempfile
    tmp = tempfile.mkdtemp(prefix="mr_nullcol_")
    path = os.path.join(tmp, "USDJPY_ticks.csv")
    rows = 40_000                      # comfortably more than one 1 MB block
    tab = "\t"
    with open(path, "w", newline="\n") as fh:
        fh.write(tab.join(("<DATE>", "<TIME>", "<BID>", "<ASK>", "<LAST>",
                           "<VOLUME>", "<FLAGS>")) + "\n")
        for i in range(rows):
            clock = f"{i // 3600 % 24:02d}:{i // 60 % 60:02d}:{i % 60:02d}.000"
            fh.write(tab.join(("2016.01.04", clock, f"{120.186 + i * 1e-5:.5f}",
                               f"{120.246 + i * 1e-5:.5f}", "", "", "6")) + "\n")
        fh.write(tab.join(("2016.01.05", "01:00:00.000", "119.420", "119.430",
                           "119.429", "3", "6")) + "\n")
    keep, loader.CACHE_DIR = loader.CACHE_DIR, os.path.join(tmp, "cache")
    try:
        assert os.path.getsize(path) > loader.BLOCK, "fixture must span two blocks"
        src = Source(path)
        assert src.kind == "tick" and src.cols["close"] == "<LAST>"
        meta, cols = mapped(path)                  # used to raise here
        assert meta["rows"] == rows + 1, meta["rows"]
        assert np.isfinite(cols["close"]).sum() == 1, "only the last row has a <LAST>"
        assert cols["close"][-1] == 119.429
        # <VOLUME> is empty for the same long run and was null-typed too
        assert np.isfinite(cols["vol"]).sum() == 1 and cols["vol"][-1] == 3
        # with a book the price is the mid, all the way through, gaps filled
        assert np.isfinite(cols["price"]).all()
        assert np.isclose(cols["price"][0], (120.186 + 120.246) / 2)
        assert np.isclose(cols["price"][-1], (119.420 + 119.430) / 2),             "a sporadic <LAST> must not pull the price off the book"
        print(f"  empty-first-block column: {meta['rows']:,} rows parsed, "
              f"<LAST> only at the end, price gap-free")
    finally:
        loader.CACHE_DIR = keep
        shutil.rmtree(tmp, ignore_errors=True)


def test_scrollback_is_the_whole_file():
    f = Feed(os.path.join(D, "NIFTY_1min.parquet"))
    f.consume(np.inf)
    assert f.bars.n == f.n, (f.bars.n, f.n)
    assert f.bars.view("close").size == f.n
    print(f"  scroll-back: all {f.n:,} bars addressable, nothing dropped")


def test_tick_aggregation_matches_pandas():
    path = os.path.join(D, "EURUSD_ticks.csv")
    f = Feed(path, tf=60.0)
    while not f.eof or f._pending():
        f.consume(np.inf)
    bars = f.bar_view()

    raw = pd.read_csv(path)
    t = pd.to_datetime(raw["<DATE>"] + " " + raw["<TIME>"], format="%Y.%m.%d %H:%M:%S.%f")
    g = pd.Series(raw["<LAST>"].values, index=t).resample("60s").ohlc().dropna()
    assert len(g) == len(bars["ts"]), (len(g), len(bars["ts"]))
    assert np.allclose(g["open"].values, bars["open"])
    assert np.allclose(g["high"].values, bars["high"])
    assert np.allclose(g["low"].values, bars["low"])
    assert np.allclose(g["close"].values, bars["close"])
    v = pd.Series(raw["<VOLUME>"].values, index=t).resample("60s").sum()
    assert np.isclose(np.nansum(bars["vol"]), v.sum())
    print(f"  tick->bar: {len(bars['ts'])} 1-min bars match pandas resample")

    f.set_tf(300.0)                               # retimeframe rebuilds every bar
    b5 = f.bar_view()
    assert abs(len(b5["ts"]) - len(bars["ts"]) / 5) < 2, len(b5["ts"])
    assert np.isclose(np.nanmax(b5["high"]), np.nanmax(bars["high"]))
    assert np.isclose(np.nanmin(b5["low"]), np.nanmin(bars["low"]))


def test_clock_budget_and_sync():
    feeds = [Feed(os.path.join(D, fn)) for fn in EXPECT]
    c = Clock(fps=30.0, mode="synced")
    for f in feeds:
        c.add(f)
    budget, frames = 7, 400
    prev = c.t
    for _ in range(frames):
        before = [f.count for f in feeds]
        c.step(budget=budget)
        assert c.t >= prev, "clock went backwards"
        prev = c.t
        for f, b0 in zip(feeds, before):
            assert f.count - b0 <= budget, f"{f.name} got {f.count - b0} > budget {budget}"
            if f.last:
                assert f.last["ts"] <= c.t + 1e-6, f"{f.name} ran ahead of the clock"
    assert c.events > 0 and sum(f.count for f in feeds) == c.events
    print(f"  synced: {c.events} events over {frames} frames, {len(feeds)} feeds in step")


def test_independent_mode_runs_every_market():
    """Files covering different years must all replay; a shared clock would stall them."""
    feeds = [Feed(os.path.join(D, fn)) for fn in EXPECT]
    c = Clock(fps=30.0)
    assert c.mode == "independent"
    for f in feeds:
        c.add(f)
    for _ in range(50):
        c.step(budget=4)
    for f in feeds:
        assert 0 < f.count <= 200, (f.name, f.count)
        assert f.last, f.name
    print("  independent: all %d markets live (%s)"
          % (len(feeds), ", ".join(f"{f.name}={f.count}" for f in feeds)))


def test_full_replay_is_lossless():
    path = os.path.join(D, "NIFTY_1min.parquet")
    total = sum(b["ts"].size for b in Source(path).batches())
    f = Feed(path)
    c = Clock()
    c.add(f)
    while not c.done:
        if c.step(budget=5000) == 0:
            break
    assert f.count == total, (f.count, total)
    print(f"  replayed all {total:,} bars")
    c.restart()
    assert f.count == 0 and f.bars.n == 0 and c.t is not None
    print("  restart clean")


def test_gaps_are_skipped():
    f = Feed(os.path.join(D, "RELIANCE_daily.csv"))
    c = Clock()
    c.add(f)
    t0 = c.t
    for _ in range(20):
        c.step(budget=1)
    # 20 daily bars span ~4 weeks of calendar time: the clock must jump, not tick in realtime
    assert c.t - t0 > 15 * 86400, c.t - t0
    assert f.count <= 20
    print(f"  gap skip: 20 steps advanced {(c.t - t0)/86400:.0f} calendar days")


if __name__ == "__main__":
    for fn in list(globals()):
        if fn.startswith("test_"):
            print(fn)
            globals()[fn]()
    print("\nall checks passed")
