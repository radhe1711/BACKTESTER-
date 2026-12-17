"""Self-check: python test_engine.py   (needs sample_data/, run make_samples.py first)"""
import os
import shutil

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


def test_base_bars_match_the_tick_path():
    """The cache's second bars must aggregate to exactly the tick-path bars.

    This is what makes a 1 TB tick file usable: a timeframe change reads the
    base columns instead of every tick.  The saving is worthless if the bars
    come out different, so check every timeframe the app offers against the
    path it replaces, rather than trusting that max-of-maxes is a max.
    """
    for fn in ("EURUSD_ticks.csv", "BTCUSD_ticks.csv"):
        f = Feed(os.path.join(D, fn))
        assert f._base is not None, f"{fn}: the cache wrote no base bars"
        assert f._base["ts"].size < f.n, (
            f"{fn}: base bars ({f._base['ts'].size:,}) must be fewer than ticks ({f.n:,})")
        for tf in (1, 5, 60, 300, 3600, 86400):
            f.set_tf(tf)
            fast = {k: np.array(v) for k, v in f._bars.items()}
            fast_s = np.array(f._starts)
            keep, f._base = f._base, None          # force the old tick path
            try:
                f.set_tf(tf)
                slow, slow_s = f._bars, f._starts
            finally:
                f._base = keep
            assert np.array_equal(fast_s, slow_s), f"{fn} {tf}s: first-tick indices differ"
            for k in BAR_KEYS:
                a, b = fast[k], np.asarray(slow[k])
                assert a.shape == b.shape, (fn, tf, k, a.shape, b.shape)
                assert np.array_equal(a, b, equal_nan=True), (
                    f"{fn} {tf}s {k}: {int((~np.isclose(a, b, equal_nan=True)).sum())} bars differ")
        f.set_tf(60)
        print(f"  {fn:22s} {f.n:>9,} ticks -> {f._base['ts'].size:>8,} base bars "
              f"({f._base['ts'].size / f.n:.1%}), identical on 6 timeframes")


def test_base_bars_survive_a_batch_boundary():
    """A second split across two read batches must still make one bar.

    The writer holds the open bar back between batches; if it did not, a bar
    would be emitted twice with half its ticks each.
    """
    import loader as L
    path = os.path.join(D, "EURUSD_ticks.csv")
    f = Feed(path)
    bts = f._base["ts"]
    assert bts.size, "no base bars"
    assert (np.diff(bts) > 0).all(), "base bar timestamps repeat or go backwards"
    idx = f._base["i"]
    assert (np.diff(idx) > 0).all(), "base bar tick indices repeat or go backwards"
    assert idx[0] == 0, idx[0]
    # every tick must fall inside the bar whose index range covers it
    ts = np.asarray(f.ts)
    which = np.searchsorted(idx, np.arange(ts.size), "right") - 1
    assert np.array_equal(np.floor(ts / L.BASE_TF) * L.BASE_TF, bts[which]), (
        "a tick is filed under the wrong second")
    print(f"  every one of {ts.size:,} ticks sits in the right second bar")


def test_bar_view_window_equals_the_whole_history():
    """bar_view(start) must be exactly what bar_view(0) held from start on.

    The chart stopped asking for the whole history to keep a frame on a long
    tick file; it is only allowed to do that if the window is identical.
    """
    for fn, tf in (("EURUSD_ticks.csv", 60), ("BTCUSD_ticks.csv", 300),
                   ("NIFTY_1min.parquet", 60), ("RELIANCE_daily.csv", 86400)):
        f = Feed(os.path.join(D, fn), tf=tf)
        for frac in (0.37, 1.0):
            f.i = int(f.n * frac)
            k = f.bar_count
            whole = f.bar_view()
            assert whole["ts"].size == k, (fn, whole["ts"].size, k)
            for start in (0, 1, k // 3, max(0, k - 240), k):
                part = f.bar_view(start)
                for key in BAR_KEYS:
                    a, b = whole[key][start:], part[key]
                    assert a.shape == b.shape, (fn, start, key, a.shape, b.shape)
                    assert np.array_equal(a, b, equal_nan=True), (fn, start, key)
        print(f"  {fn:22s} window == history at every start, {k:,} bars")


def test_conversion_reports_progress():
    """A first build must report rows as it goes, and say when it is done.

    A 1 TB file is hours of one-pass conversion; without this the window has
    nothing to show for any of it.
    """
    import shutil, loader as L
    path = os.path.join(D, "EURUSD_ticks.csv")
    shutil.rmtree(cache_dir(path), ignore_errors=True)
    seen = []
    old, L.PROGRESS_EVERY = L.PROGRESS_EVERY, 4096      # sample file is small
    try:
        meta, cols = mapped(path, seen.append)
    finally:
        L.PROGRESS_EVERY = old
    assert len(seen) > 2, f"only {len(seen)} progress calls"
    assert seen[-1] is None, "the last call must say finished"
    rows = [x for x in seen if x is not None]
    assert rows == sorted(rows) and rows[0] > 0, rows[:5]
    assert rows[-1] <= meta["rows"], (rows[-1], meta["rows"])
    # a cache that is already there is mapped, not rebuilt, so nothing reports
    again = []
    mapped(path, again.append)
    assert again == [], f"a warm cache reported {len(again)} times"
    print(f"  conversion reported {len(rows)} times up to {rows[-1]:,} rows, "
          f"silent on reopen")


def test_one_x_is_real_time():
    """At 1x a minute of market must take a real minute.

    It used to take 2.4 real seconds: "1x" meant ten events a second, an event
    budget rather than a clock, so the speed depended on how dense the file
    was instead of on time.
    """
    for fn in ("EURUSD_ticks.csv", "BTCUSD_ticks.csv"):
        f = Feed(os.path.join(D, fn), tf=60)
        c = Clock(fps=60.0)
        c.add(f)
        c.speed = 1.0
        dt, frames = 1.0 / 60, 0
        while f.bar_count < 2 and frames < 60 * 300:
            c.step(dt, cap=1 << 20)
            frames += 1
        real = frames * dt
        assert 57.0 <= real <= 63.0, f"{fn}: one 1-minute bar took {real:.1f} real s at 1x"
        print(f"  {fn:22s} one 1-minute bar in {real:.1f} real seconds at 1x")


def test_speed_multiplies_real_time():
    """Speed must be a multiplier on the clock, not a data rate."""
    f = Feed(os.path.join(D, "EURUSD_ticks.csv"), tf=60)
    start = float(f.ts[0])
    for mult in (1, 2, 10, 100, 1000):
        f.reset()
        c = Clock(fps=60.0)
        c.add(f)
        c.speed = float(mult)
        for _ in range(600):                     # 10 real seconds at 60 fps
            c.step(1.0 / 60, cap=1 << 20)
        covered = f.t - start
        want = 10.0 * mult
        # Gaps are jumped, so the clock may run ahead of the multiplier but
        # must never fall behind it.
        assert covered >= want * 0.98, (
            f"{mult}x covered {covered:.0f} simulated s in 10 real s, wanted {want:.0f}")
        print(f"  {mult:>5}x: 10 real seconds replayed {covered:>10,.0f} simulated seconds")


def test_dead_air_is_jumped_not_waited_out():
    """A shut market must be skipped; a quiet one must not.

    Without this, 1x on a file with an overnight in it would sit for sixteen
    real hours showing nothing.
    """
    import tempfile
    d = tempfile.mkdtemp()
    path = os.path.join(d, "gapped.csv")
    # two sessions a tick a second, with sixteen hours of nothing between them
    rows = ["timestamp,bid,ask,volume"]
    for i in range(600):
        rows.append(f"{1700000000 + i}.0,1.1000,1.1001,1")
    for i in range(600):
        rows.append(f"{1700000000 + 16 * 3600 + i}.0,1.2000,1.2001,1")
    open(path, "w").write("\n".join(rows) + "\n")

    f = Feed(path, tf=60)
    c = Clock(fps=60.0)
    c.add(f)
    c.speed = 1.0
    frames = 0
    while f.count < f.n and frames < 60 * 3000:
        c.step(1.0 / 60, cap=1 << 20)
        frames += 1
    real = frames / 60.0
    # 1200 seconds of actual market, plus one frame to cross the gap.  Waiting
    # the gap out at 1x would be 16 hours.
    assert real < 1400, f"the overnight was waited out: {real:.0f} real s"
    assert real > 1100, f"the live sessions were skipped too: {real:.0f} real s"
    assert f.count == f.n, (f.count, f.n)
    print(f"  600 s + 16 h gap + 600 s replayed in {real:.0f} real seconds at 1x")


def test_step_still_advances_one_row():
    """Step must move regardless of speed: at 1x a frame of time is nothing."""
    f = Feed(os.path.join(D, "EURUSD_ticks.csv"), tf=60)
    c = Clock(fps=60.0)
    c.add(f)
    c.speed = 1.0
    before = f.count
    c.step(budget=1)
    assert f.count == before + 1, (before, f.count)
    # and playing on from a step must not jump back or leap forward
    t_after_step = f.t
    c.step(1.0 / 60, cap=1 << 20)
    assert f.t >= t_after_step, (t_after_step, f.t)
    assert f.t - t_after_step < 1.0, "playing after Step jumped the clock"
    print("  Step advances one row and leaves the clock where it put it")


def _walk_csv(tmp, n=200_000):
    """A synthetic tick CSV big enough that two builds of it really overlap."""
    path = os.path.join(tmp, "walk.csv")
    px = 100 + np.cumsum(np.random.default_rng(5).standard_normal(n) * 0.01)
    with open(path, "w") as fh:
        fh.write("time,bid,ask\n")
        fh.writelines(f"{1_700_000_000 + i},{q - 1e-4:.5f},{q + 1e-4:.5f}\n"
                      for i, q in enumerate(px))
    return path, n


def test_two_builders_of_one_file_do_not_wipe_each_other():
    """Two cache builds of the same file must both come out whole.

    The temp directory was out + ".part" for every builder, and a build
    deletes it on its first line -- so a second app window opening the same
    new file deleted the first one's half-written columns underneath it.
    Raced four times: both sides failed three of them, with "index 1199999 is
    out of bounds for axis 0 with size 932760" from the one that mapped a
    truncated cache, and a missing meta.json from the other.
    """
    import tempfile, threading
    tmp = tempfile.mkdtemp()
    path, n = _walk_csv(tmp)
    was, loader.CACHE_DIR = loader.CACHE_DIR, os.path.join(tmp, "cache")
    got = []
    try:
        ready = threading.Barrier(2)

        def build():
            ready.wait()
            try:
                meta, cols = mapped(path)
                got.append((meta["rows"], int(cols["ts"].size)))
            except Exception as exc:
                got.append(f"{type(exc).__name__}: {exc}")

        threads = [threading.Thread(target=build) for _ in range(2)]
        for th in threads:
            th.start()
        for th in threads:
            th.join()
        # and no half-built directory left lying about
        left = sorted(os.listdir(loader.CACHE_DIR))
        assert all(".part" not in d for d in left), left
    finally:
        loader.CACHE_DIR = was
        shutil.rmtree(tmp, ignore_errors=True)
    assert got == [(n, n), (n, n)], got
    print(f"  two builders of one {n:,}-row file both got {n:,} rows, nothing left over")


def test_a_rebuilt_cache_replaces_the_old_one():
    """Re-exporting a file must not leave its old cache behind for ever.

    The folder is named after a hash of the path, size and mtime, so every
    re-export was a new folder and the old one stayed: one 38.7 MB file
    exported three times left three full copies, 330 MB, and nothing on disk
    said which belonged to what.
    """
    import tempfile
    tmp = tempfile.mkdtemp()
    path, n = _walk_csv(tmp, 20_000)
    other = os.path.join(tmp, "other.csv")
    shutil.copyfile(path, other)
    was, loader.CACHE_DIR = loader.CACHE_DIR, os.path.join(tmp, "cache")
    try:
        mapped(other)                       # a second file, which must survive
        seen = []
        for k in range(3):
            os.utime(path, (1.7e9 + k * 86400, 1.7e9 + k * 86400))
            meta, cols = mapped(path)
            assert meta["rows"] == n, meta["rows"]
            seen.append(cache_dir(path))
            mine = [d for d in os.listdir(loader.CACHE_DIR)
                    if os.path.basename(seen[-1]) == d]
            assert mine, "the cache we just built is not there"
        assert len(set(seen)) == 3, "a new mtime must be a new cache"
        left = set(os.listdir(loader.CACHE_DIR))
        assert os.path.basename(seen[-1]) in left, "the newest cache was removed"
        assert not (left & {os.path.basename(d) for d in seen[:2]}), "stale caches kept"
        assert os.path.basename(cache_dir(other)) in left, "another file's cache removed"
        assert len(left) == 2, sorted(left)
    finally:
        loader.CACHE_DIR = was
        shutil.rmtree(tmp, ignore_errors=True)
    print("  three exports of one file leave one cache, and another file's is untouched")


def test_the_bars_carry_the_spread_the_quotes_had():
    """A run off mid bars pays no spread, which is money it never had.

    The cache stores the mid of bid and ask as one price column, so a bar built
    from it opens at a price that was never quoted: half a spread better than
    the ask a buyer pays, and half better than the bid a seller gets.  On a
    currency pair that is one pip wide, that gap is about ten of the quote
    currency a round turn on a 100,000-unit position, which on a few thousand
    trades outweighs what such a run reports as its result -- so the bars have
    to be able to say what the spread was at each fill.
    """
    import tempfile
    tmp = tempfile.mkdtemp()
    was, loader.CACHE_DIR = loader.CACHE_DIR, os.path.join(tmp, "cache")
    try:
        n = 40_000
        rng = np.random.default_rng(11)
        px = 100 + np.cumsum(rng.standard_normal(n) * 0.01)
        # A spread that moves, so a wrong index cannot pass by luck.  Rounded
        # to what the file will hold, so the comparison below is exact rather
        # than within whatever the CSV kept.
        half = 0.005 + 0.004 * np.sin(np.arange(n) / 97.0)
        bid, ask = np.round(px - half, 6), np.round(px + half, 6)
        path = os.path.join(tmp, "quotes.csv")
        with open(path, "w") as fh:
            fh.write("time,bid,ask\n")
            fh.writelines(f"{1_700_000_000 + i},{b:.6f},{a:.6f}\n"
                          for i, (b, a) in enumerate(zip(bid, ask)))
        seen = set()
        for tf in (0.5, 1.0, 60.0, 3600.0):
            feed = Feed(path, tf=tf)
            assert feed.has_quotes, "bid and ask were in the file"
            bars = feed.all_bars()
            assert "spread" in bars, tf
            starts = np.asarray(feed._starts, dtype="int64")
            want = (ask - bid)[starts]
            assert np.allclose(bars["spread"], want, atol=1e-12), (
                tf, bars["spread"][:3], want[:3])
            assert bars["spread"].size == bars["open"].size == starts.size, tf
            # the mid is halfway between the quotes, which is why it costs
            assert np.allclose(bars["open"], ((ask + bid) / 2.0)[starts], atol=1e-12), tf
            seen.add(feed._base is not None and tf >= feed._base_tf)
        assert seen == {True, False}, (
            "both the tick path and the base-bar path must be exercised", seen)
        # A file with no quotes carries none, and a run on it is not charged.
        plain = os.path.join(tmp, "bars.csv")
        with open(plain, "w") as fh:
            fh.write("time,open,high,low,close\n")
            fh.writelines(f"{1_700_000_000 + i * 60},{p:.5f},{p:.5f},{p:.5f},{p:.5f}\n"
                          for i, p in enumerate(px[:500]))
        quiet = Feed(plain, tf=60.0)
        assert not quiet.has_quotes and quiet.bar_spread() is None
        assert "spread" not in quiet.all_bars()
        print("  the spread at each bar's opening tick, on both bar-building paths")
    finally:
        loader.CACHE_DIR = was
        shutil.rmtree(tmp, ignore_errors=True)



def test_one_second_bars_are_not_copied_and_the_window_follows_the_timeframe():
    """At the cache's own resolution the bars are the cache, not a copy of it.

    Copying them cost 56 bytes a second of trading, which on years of ticks is
    more memory than a laptop has.  And bars.view must read the timeframe the
    feed is on now, not the one it was opened at.
    """
    import engine
    f = Feed(os.path.join(D, "EURUSD_ticks.csv"), tf=60)
    f.i = f.n
    f.set_tf(1)
    assert all(f._bars[k] is f._base[k] for k in BAR_KEYS), "1s bars were copied"
    assert np.array_equal(f.bars.view("close"), f.all_bars()["close"])
    last = f.bar_view(f.bar_count - 3)
    assert last["close"].size == 3 and np.isfinite(last["close"]).all()
    sp = f.bar_spread()
    assert sp.size == f.bar_count and (sp >= 0).all()
    f.set_tf(60)
    assert f.bars.view("close").size == f.bar_count, "bars window still on 1s"
    # the sliced whole-column pass must find the same edges as one big pass
    keep = engine.SLICE
    try:
        f.set_tf(5)
        whole = np.array(f._starts)
        engine.SLICE = 7
        f.set_tf(5)
        assert np.array_equal(whole, f._starts), "slicing moved a bar edge"
    finally:
        engine.SLICE = keep
    print(f"  1s bars map the cache ({f._base['ts'].size:,} rows), window follows set_tf")

if __name__ == "__main__":
    for fn in list(globals()):
        if fn.startswith("test_"):
            print(fn)
            globals()[fn]()
    print("\nall checks passed")
