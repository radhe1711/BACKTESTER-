"""Market replay engine: memory-mapped columns, one cursor per market, one clock.

Each file is converted once into plain float64 columns on disk (see
loader.mapped) and then memory-mapped, so replaying is slicing an array: there
is no per-market prefetch buffer, no re-parse on Restart, and scroll-back goes
all the way to the first row.  A market nobody is watching costs a file handle.

The clock is wall-clock-paced: speed multiplies real time, so 1x replays one
simulated second per real second and a one-minute candle takes a real minute to
close.  Dead air -- an overnight, a weekend, a holiday -- is jumped rather than
waited out, judged against each feed's own average spacing, so a quiet minute
of ticks is still lived through while a shut market is not.
"""
from __future__ import annotations

import numpy as np

from loader import aggregate, mapped

# A gap longer than this many times a feed's own average spacing is treated as
# the market being shut, and is jumped rather than waited out.  Sitting through
# a quiet minute is the point of 1x; sitting through a weekend is not.
GAP_SKIP = 20.0
TICK_KEYS = ("ts", "bid", "ask", "close", "vol", "price")
BAR_KEYS = ("ts", "open", "high", "low", "close", "vol")
SLICE = 1 << 22          # rows a whole-column pass takes at once


class Window:
    """Read-only view of however much of a column set the replay has reached."""

    def __init__(self, cols, pos):
        self._c, self._pos = cols, pos

    @property
    def n(self):
        return self._pos()

    def view(self, key, start=0):
        n = self._pos()
        a = self._c.get(key)
        if a is None:
            return np.full(max(0, n - start), np.nan)
        return np.asarray(a[start:n])


class Feed:
    """One market: a cursor over its cached columns, plus bars for tick data."""

    def __init__(self, path, tf=60.0, progress=None):
        self.path = path
        # progress(rows) while the cache is built, progress(None) when it is
        # done; only ever fires on a file's first open.
        meta, self.c = mapped(path, progress)
        self.name, self.kind, self.cols = meta["name"], meta["kind"], meta["cols"]
        self.ts = self.c["ts"]
        self.n = int(meta["rows"])
        self.i = 0
        self.skipped = 0
        self.t = None             # this feed's own simulated clock
        # Average spacing between rows, used only to tell a quiet market from a
        # shut one.  Two reads, whatever the file size.
        span = float(self.ts[self.n - 1] - self.ts[0]) if self.n > 1 else 0.0
        self.mean_gap = span / (self.n - 1) if self.n > 1 and span > 0 else 0.0
        self._span = 4096             # rows a cursor search may have to look at
        self._last_at, self._last = -1, {}
        self._day = self._day_base = None
        self._day_i = 0
        self.tf = float(tf)
        self.has_quotes = self.kind == "tick" and "bid" in self.cols and "ask" in self.cols
        self.ticks = Window(self.c, lambda: self.i) if self.kind == "tick" else None
        # Second bars written by the cache, when the file is big enough to
        # have them: set_tf aggregates these instead of re-reading every tick.
        self._base_tf = float(meta.get("base_tf") or 0.0)
        self._base = ({k: self.c["base_" + k] for k in
                       ("ts", "open", "high", "low", "close", "vol", "i")}
                      if meta.get("base_rows") else None)
        self._bars = self._starts = None
        self._spread = self._spread_tf = None
        self._build_bars()
        self.bars = Window(self._bars if self.kind == "tick" else self.c, self._bar_count)

    def __repr__(self):
        return f"<Feed {self.name} {self.kind} {self.i:,}/{self.n:,}>"

    # -- derived bars --------------------------------------------------------
    def _bar_starts(self, ts):
        """Index of the first tick of every non-empty bar.

        set_tf runs this on the GUI thread, so it is what the window waits for
        when somebody changes the timeframe.  The bar edges are known in
        advance and ts is sorted, so binary-search the edges instead of
        passing over every tick: O(bars log n), and nothing tick-sized is
        allocated.  Measured on 3 M ticks, against the full pass:

            1m   28.0 ms -> 1.87 ms      peak temporary 48 MB -> 0.8 MB
            5m   27.4 ms -> 0.64 ms
            1h   37.0 ms -> 0.03 ms

        Only when there are few enough bars, though.  The search costs
        nb*log2(n) against the full pass's n, so a short timeframe loses: at 1s
        on this file it took 111 ms against the full pass's 26 ms.  Measured,
        the crossover sits between nb/n = 0.027 (7.9 ms against 17.3) and
        0.080 (40.3 against 25.1), and n/log2(n) falls inside that gap -- so
        the textbook comparison is the switch, with bit_length as log2.
        Seconds-long bars take the full pass, a minute and up take the search.
        """
        n = ts.size
        if n == 0:
            return np.zeros(0, dtype="int64")
        b0 = int(np.floor(ts[0] / self.tf))
        nb = int(np.floor(ts[-1] / self.tf)) - b0 + 1
        if nb <= 0 or nb * n.bit_length() >= n:
            # A slice at a time: the whole column at once allocated 17 bytes a
            # row of temporaries, 2.6 GB on a 150 M-row column, on top of the
            # bars themselves -- enough to take a short timeframe on a long
            # file past what a laptop has.  Each slice starts one row early so
            # a change on its first row is still seen.
            # != on neighbours costs one byte a row; np.diff cost eight.
            parts = [np.zeros(1, dtype="int64")]
            for a in range(0, n, SLICE):
                lo = max(a - 1, 0)
                bucket = np.floor(np.asarray(ts[lo:a + SLICE]) / self.tf)
                parts.append(np.flatnonzero(bucket[1:] != bucket[:-1]) + (lo + 1))
            return np.concatenate(parts)
        edges = (b0 + np.arange(nb, dtype="int64")) * self.tf
        idx = np.searchsorted(ts, edges, side="left")
        ext = np.empty(nb + 1, dtype=idx.dtype)
        ext[:-1], ext[-1] = idx, n
        return ext[:-1][ext[:-1] < ext[1:]]          # drop the empty buckets

    def _from_base(self):
        """Bars aggregated from the cache's second bars, not from the ticks.

        Reads a column sized by seconds of trading rather than by ticks, which
        is what lets a timeframe change finish on a file too big to pass over.
        The answer is bit-identical to the tick path -- max of maxes is a max,
        the first tick of the first second is the open -- and test_engine.py
        asserts that on every timeframe rather than trusting the argument.
        """
        if self.tf == self._base_tf:
            # One base bar is one bar, so the cache already holds this
            # timeframe: map it rather than copy it.  Copying cost 56 bytes a
            # second of trading -- 8 GB for ten years of ticks at 1s -- and
            # aggregate() would only have handed back the same numbers.
            # _starts stays float64 like every cache column; exact to 2**53.
            self._starts = self._base["i"]
            self._bars = {k: self._base[k] for k in BAR_KEYS}
            return
        bts = self._base["ts"]
        s = self._bar_starts(bts)
        if not s.size:
            self._starts = np.zeros(0, dtype="int64")
            self._bars = {k: np.empty(0) for k in BAR_KEYS}
            return
        b = self._base
        # Tick indices, because the cursor and the live partial bar are counted
        # in ticks; only the aggregation moved off them.
        self._starts = b["i"][s].astype("int64")
        self._bars = aggregate(s, bts, b["open"], b["high"], b["low"],
                               b["close"], b["vol"], self.tf)

    def _build_bars(self):
        """Bucket the whole tick file into bars once; replay then just slices."""
        if self.kind != "tick":
            return
        # Whole multiples of the base only: a 1.5 s bar would split a base bar,
        # and both halves would land on one side of the edge.
        if self._base is not None and self.tf >= self._base_tf > 0 and abs(
                self.tf / self._base_tf - round(self.tf / self._base_tf)) < 1e-9:
            self._from_base()
            return
        ts, p = np.asarray(self.ts), np.asarray(self.c["price"])
        s = self._starts = self._bar_starts(ts)
        if not s.size:
            self._bars = {k: np.empty(0) for k in BAR_KEYS}
            return
        v = self.c.get("vol")
        if v is None:
            vol = np.zeros(ts.size)
        else:
            v = np.asarray(v)
            # nan_to_num copies the whole column, eight bytes a tick.  Most
            # files have no gap in volume, so test first and copy only if one
            # is there: one pass and one byte a tick in the usual case.
            vol = v if not np.isnan(v).any() else np.nan_to_num(v)
        self._bars = aggregate(s, ts, p, p, p, p, vol, self.tf)

    def _bar_count(self):
        if self.kind != "tick":
            return self.i
        return 0 if not self.i else int(np.searchsorted(self._starts, self.i - 1, "right"))

    @property
    def bar_count(self):
        """How many bars the replay has reached, without building a view."""
        return self._bar_count()

    def bar_view(self, start=0):
        """Bars from `start` to the replay's position, last one live from ticks.

        A chart draws a few hundred bars but used to be handed every bar
        reached so far, copied, once per chart per frame: six columns at eight
        bytes a bar.  Measured on 4 M ticks spanning 8 years, 2.58 M one-minute
        bars:

            whole history   18.74 ms a frame, 118 MB copied
            240 bars drawn   0.01 ms a frame

        against a 6.94 ms budget on a 144 Hz screen -- so one chart on a long
        tick file
        could not hold a frame, whatever else was switched off.  Callers pass
        the first bar they need; `bar_count` gives the total they used to read
        off the result.  Only tick files paid it: a bar file's view is a slice
        of the memory map and was never copied.
        """
        k = self._bar_count()
        start = max(0, min(int(start), k))
        if self.kind != "tick":
            return {x: (np.asarray(self.c[x][start:k]) if x in self.c
                        else np.full(k - start, np.nan)) for x in BAR_KEYS}
        if not k:
            return {x: np.empty(0) for x in BAR_KEYS}
        out = {x: np.array(self._bars[x][start:k]) for x in BAR_KEYS}
        # The newest bar is still filling, so take it from the ticks delivered
        # rather than from the cached aggregate.  Skipped when the window ends
        # before it.
        if k > start:
            p = np.asarray(self.c["price"][int(self._starts[k - 1]):self.i])
            if p.size:
                out["open"][-1], out["close"][-1] = p[0], p[-1]
                out["high"][-1], out["low"][-1] = np.nanmax(p), np.nanmin(p)
        return out

    def bar_spread(self):
        """Ask minus bid at each bar's opening tick, or None without quotes.

        The cached price column is the mid of bid and ask, so a backtest run
        off these bars fills at a price nobody ever traded at: half a spread
        better than the truth on the way in, and again on the way out.  On a
        currency pair that is one pip wide, that is about ten of the quote
        currency a round turn on a 100,000-unit position, so the backtester has
        to be able to charge it rather than fill at a price nobody quoted.

        `_starts` already holds the tick index each bar opened at, so this is
        one gather and no change to what is on disk.  Built when it is asked
        for rather than in _build_bars: a chart never wants it, and on a long
        tick file the gather walks pages across the whole file.
        """
        if not self.has_quotes or self._starts is None or not len(self._starts):
            return None
        if self._spread_tf == self.tf and self._spread is not None:
            return self._spread
        ask, bid = np.asarray(self.c["ask"]), np.asarray(self.c["bid"])
        out = np.empty(len(self._starts))
        # In slices, so the temporaries stay small however many bars there are.
        for a in range(0, out.size, SLICE):
            at = np.asarray(self._starts[a:a + SLICE], dtype="int64")
            sp = ask[at] - bid[at]
            # A missing or crossed quote is not a spread; charging a negative
            # one would pay the trader for crossing it.
            out[a:a + SLICE] = np.where(np.isfinite(sp) & (sp > 0.0), sp, 0.0)
        self._spread = out
        self._spread_tf = self.tf
        return self._spread

    def all_bars(self):
        """Every bar in the file, not only the ones the replay has reached.

        bar_view stops at the cursor, which is what a chart wants.  The
        tester wants the whole series, and wants it without moving the
        cursor, so that a run leaves the replay where the user left it.
        Carries `spread` as well when the file has bid and ask, so that a run
        pays what the quotes say rather than filling at the mid.
        """
        if self.kind != "tick":
            return {x: (np.asarray(self.c[x]) if x in self.c
                        else np.full(self.n, np.nan)) for x in BAR_KEYS}
        out = {x: np.asarray(self._bars[x]) for x in BAR_KEYS}
        sp = self.bar_spread()
        if sp is not None:
            out["spread"] = sp
        return out

    def set_tf(self, tf):
        self.tf = float(tf)
        self._spread = self._spread_tf = None
        self._build_bars()
        if self.kind == "tick":
            # The Window holds the dict it was given: without this it kept
            # reading the bars of the timeframe the feed was opened at, and
            # kept them alive in memory as well.
            self.bars = Window(self._bars, self._bar_count)

    # -- cursor --------------------------------------------------------------
    @property
    def count(self):
        return self.i

    @property
    def eof(self):
        return self.i >= self.n

    def _pending(self):
        return self.n - self.i

    @property
    def last(self):
        """Latest row, cached per cursor position.

        The watch list asks for it once per visible cell, and every field is a
        separate read out of a memory-mapped column, so building it per cell was
        the single biggest cost of a 500-row list.
        """
        if self._last_at == self.i:
            return self._last
        i = self.i - 1
        if i < 0:
            self._last_at, self._last = self.i, {}
            return self._last
        g = lambda k: float(self.c[k][i]) if k in self.c else np.nan
        if self.kind == "tick":
            d = {"ts": float(self.ts[i]), "bid": g("bid"), "ask": g("ask"),
                 "price": g("price"), "vol": g("vol")}
        else:
            d = {"ts": float(self.ts[i]), "price": g("close"), "open": g("open"),
                 "high": g("high"), "low": g("low"), "vol": g("vol"),
                 "bid": np.nan, "ask": np.nan}
        self._last_at, self._last = self.i, d
        return d

    def reset(self):
        self.i = self.skipped = 0
        self.t = None
        self._last_at, self._last = -1, {}
        self._day = self._day_base = None
        self._day_i = 0

    def day_change(self):
        """Percent against the previous day's close, the way a broker shows it.

        Anchoring to the first row instead would read +36000% on eleven years of
        history.  The day boundary is searched once per day per market, and only
        for the rows the watch list is actually showing.
        """
        L = self.last
        px = L.get("price", np.nan)
        if not np.isfinite(px):
            return np.nan
        day = L["ts"] - L["ts"] % 86400.0
        if day != self._day:
            col = self.c.get("price")
            if col is None or not col.size:
                return np.nan
            # the cursor only moves forward, so the new day starts somewhere
            # between the last one and here: searching the whole column instead
            # costs 500 full-column binary searches a repaint on the wall view
            lo = self._day_i if day > (self._day or -np.inf) else 0
            j = lo + int(np.searchsorted(self.ts[lo:self.i], day, "left"))
            self._day, self._day_i = day, j
            self._day_base = float(col[j - 1 if j else 0])
        base = self._day_base
        return (px / base - 1.0) * 100.0 if base else np.nan

    def next_ts(self):
        return float(self.ts[self.i]) if self.i < self.n else None

    def target_ts(self, budget):
        """Timestamp that would deliver at most `budget` events to this feed."""
        if self.i >= self.n:
            return None
        self._span = budget
        return float(self.ts[min(self.i + budget, self.n) - 1])

    def _upto(self, until):
        """First row past `until`.

        Searches only the slice the cursor can reach this frame: a binary search
        over the whole column touches pages spread across the entire file, which
        on 500 memory-mapped markets costs more than everything else put together.
        """
        lo, hi = self.i, self.n
        if lo >= hi:
            return lo
        end = min(hi, lo + max(1, self._span) + 1)
        j = lo + int(np.searchsorted(self.ts[lo:end], until, "right"))
        if j < end or end == hi:
            return j
        return lo + int(np.searchsorted(self.ts[lo:hi], until, "right"))

    def consume(self, until):
        j = self._upto(until)
        got = j - self.i
        self.i = j
        return got

    def advance(self, dsim, cap):
        """Move this feed's clock dsim simulated seconds.  Returns events taken.

        cap is the most rows one frame may take from this feed: a jump across a
        dense patch would otherwise hand the frame millions of them.  When it
        bites the clock falls behind real time, which is the honest answer to
        "faster than this machine can go".
        """
        if self.i >= self.n:
            return 0
        nxt = float(self.ts[self.i])
        if self.t is None:
            self.t = nxt
        target = self.t + dsim
        if nxt > target:
            # Nothing due yet.  Wait it out, unless the market is shut.
            self.t = nxt if nxt - self.t > GAP_SKIP * self.mean_gap else target
            return 0
        ceiling = float(self.ts[min(self.i + max(1, cap), self.n) - 1])
        if ceiling < target:
            target = ceiling
        got = self.consume(target)
        self.t = target
        return got

    def skip_to(self, until):
        """Fast-forward without counting it as delivered (a file joining late)."""
        j = self._upto(until)
        self.skipped += j - self.i
        self.i = j


class Clock:
    """Paces the feeds.

    "independent" (default): every market advances on its own events, so files
    covering different dates or different bar sizes all replay at a usable pace.
    "synced": one simulated instant for all feeds -- correct for cross-market
    work, but a market whose data starts later stays shut until the clock gets
    there, exactly as it would in real trading.
    """

    def __init__(self, fps=30.0, mode="independent"):
        self.feeds = []
        self.fps = float(fps)
        self.speed = 1.0          # simulated seconds per real second; 1.0 is real time
        self.mode = mode
        self.t = None
        self.events = 0

    def add(self, feed):
        first = feed.next_ts()
        if self.mode == "synced" and self.events:   # joining a replay under way
            feed.skip_to(self.t)
        elif first is not None:
            self.t = first if self.t is None else min(self.t, first)
        self.feeds.append(feed)

    def set_mode(self, mode):
        if mode != self.mode:
            self.mode = mode
            self.restart()

    def remove(self, feed):
        if feed in self.feeds:
            self.feeds.remove(feed)
        if not self.feeds:
            self.t = None

    def restart(self):
        for f in self.feeds:
            f.reset()
        starts = [t for t in (f.next_ts() for f in self.feeds) if t is not None]
        self.t = min(starts) if starts else None
        self.events = 0

    @property
    def done(self):
        return bool(self.feeds) and all(f.eof for f in self.feeds)

    def step(self, dt=None, cap=None, budget=None):
        """Advance the replay by one frame.  Returns events delivered.

        `dt` is real seconds since the last frame; the clock moves dt * speed
        of simulated time.  `cap` is the most rows one feed may give up in a
        frame, so a jump over a dense patch cannot blow the frame.

        `budget` instead hands over exactly that many rows per feed and ignores
        the clock entirely -- what Step and the tests use, where "one more
        event" is the point and real time is not.
        """
        if budget is not None:
            return self._by_events(budget)
        dsim = max(0.0, float(dt or 0.0)) * self.speed
        cap = int(cap) if cap else 1 << 30
        if self.mode == "independent":
            n = sum(f.advance(dsim, cap) for f in self.feeds)
            live = [f.t for f in self.feeds if f.t is not None]
            if live:
                self.t = max(live)
            self.events += n
            return n
        # Synced: one clock for everyone, so the dead-air test looks at the
        # earliest event any feed still has.
        nxt = [t for t in (f.next_ts() for f in self.feeds) if t is not None]
        if not nxt:
            return 0
        soonest = min(nxt)
        if self.t is None:
            self.t = soonest
        target = self.t + dsim
        if soonest > target:
            gap = max((f.mean_gap for f in self.feeds), default=0.0)
            self.t = soonest if soonest - self.t > GAP_SKIP * gap else target
            return 0
        ceilings = [t for t in (f.target_ts(cap) for f in self.feeds) if t is not None]
        if ceilings:
            target = min(target, min(ceilings))
        self.t = max(self.t, target)
        n = sum(f.consume(self.t) for f in self.feeds)
        self.events += n
        return n

    def _by_events(self, budget):
        """Deliver `budget` rows per feed, ignoring the clock.

        Each feed's own clock is moved to what it just delivered, so stepping
        and then playing carries on from here rather than jumping.
        """
        if self.mode == "independent":
            n, latest = 0, None
            for f in self.feeds:
                t = f.target_ts(budget)
                if t is None:
                    continue
                n += f.consume(t)
                f.t = t
                latest = t if latest is None else max(latest, t)
            if latest is not None:
                self.t = latest
            self.events += n
            return n
        targets = [t for t in (f.target_ts(budget) for f in self.feeds) if t is not None]
        if not targets:
            return 0
        self.t = max(self.t or -np.inf, min(targets))
        n = 0
        for f in self.feeds:
            n += f.consume(self.t)
            f.t = self.t
        self.events += n
        return n
