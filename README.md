# Market Replay

Replays historical market data the way the market produced it: one window per
market, all running at once, tick-by-tick or bar-by-bar, from real time up to
a million times it.

## Download

**[Get the installer from the latest release][latest]** -- `MarketReplay-Setup-*.exe`,
Windows, 64-bit.

Run it and the program is installed. It carries its own Python, so the machine
needs no Python, no pip and no packages. It adds **Market Replay** to the Start
Menu, and to the Desktop if you tick the box, with its own icon and no console
window. Remove it from Settings > Apps like any other program.

[latest]: https://github.com/radhe1711/BACKTESTER-/releases/latest

Or run it from the source instead:

```powershell
pip install -r requirements.txt
python app.py
```

![499 NIFTY stocks replaying at once](wall_default.png)

*499 NSE stocks, minute bars, replaying together flat out -- the Wall, which
is what you land on when you open more files than fit as charts.*

`Open Data...` (Ctrl+O) at any time, including mid-replay. Pass files on the
command line to open them at start: `python app.py data\EURUSD.csv data\NIFTY.parquet`

## Make shortcuts for a source copy

The installer above does this for you. Use `install.ps1` only when you run from
the source and want the same shortcuts:

```powershell
powershell -ExecutionPolicy Bypass -File install.ps1
```

Puts **Market Replay** on the Desktop and in the Start Menu, with its own icon
and no console window. Nothing is copied -- the shortcuts point at `app.py`
where it already lives, so editing the code changes the app. The installer
asks Python which interpreter has PySide6 and targets that one; re-run it
after moving the folder. `python icon.py` redraws `marketreplay.ico` from the
palette in `app.py`.

Run from a shell and the console stays, output and all: `app.py` only closes a
console it owns (`detach_console`), which is the one a double-click opens.

`python make_samples.py` writes four sample files in different formats to
`sample_data\`; add `--big` for a 20-million-row, 700 MB Parquet file.

## Look

Claude's palette: warm neutrals, clay accent, no cold blues. Dark by default,
`python app.py --light` for the same hues in daylight. Both are one dict each
in `THEMES` at the top of `app.py` -- change a hex there and the whole app,
candles and axes included, follows.

Up candles are deep green, down candles terracotta; clay is reserved for the
things you act on (Play, the speed fill, the last-price tag). Market name in a
serif, every number in a monospace, so prices line up column-wise as they
tick.

## Controls

| | |
|---|---|
| Ctrl+O | add data files; already-open files are not loaded twice |
| Ctrl+Shift+O | open a saved workspace |
| Ctrl+S | save the current workspace |
| Ctrl+T | Tester: run a strategy file on one market |
| Space | play / pause |
| S | one frame |
| R | rewind every market |
| Speed slider | 1x to 1,000,000x real time, logarithmic |
| 1x / 1 min/s / 1 hr/s / 1 day/s | speed presets: real time, then a minute, an hour or a day of market per real second |
| Clock | Independent or Synced (see below) |
| Mouse wheel | zoom the number of visible bars while Follow is on |
| Follow off | normal pan / zoom, chart stops auto-scrolling |
| View | Quotes (bid/ask) or Candles, per window |
| TF | bar size when building candles from ticks: 1s to 1d |
| Market Watch | every loaded market with last price and day change; double-click to chart |
| Wall (Ctrl+G) | every loaded market as one live sparkline; double-click a cell to chart it |
| | it opens by itself past 8 files -- too many to chart, so you see them all |
| Chart All | a chart window per market (fine to ~50, slow past that) |
| Ctrl+W | show / hide the watch list |
| Tile / Cascade | arrange the chart windows |
| Close Charts / Clear | close the charts / drop every market |
| GPU | draw the charts through OpenGL (off by default - see below) |

## Workspaces

**Save Workspace** (`Ctrl+S`) writes a `.mrw` file holding the open files, the
shared indicator set, the replay speed, the clock mode, and every chart's own
timeframe, view, Follow state and indicators. **Open Workspace**
(`Ctrl+Shift+O`) closes the charts and puts all of it back.

It is plain JSON, so it is readable and editable, and it stores paths rather
than data. A file that has moved since is reported by name and the rest of the
workspace still opens.

## Tester

**Tester...** (`Ctrl+T`) runs a strategy of your own over one market and tells
you what it did. It asks for two things: a strategy file, and the rules to
trade it under. The rules are optional -- there are defaults for all of them --
and you can type them into the box instead of keeping a file.

### Backtest or forward test

By default the tester runs the whole file at once and shows the report: a
backtest. Tick **Forward test: trade live as the replay plays** and it trades
the market as the replay unfolds instead. Press Play and the strategy is asked
about each bar only when the replay has closed it, fills at the next bar's
open as it arrives, and the entries and exits land on the chart as they
happen. The status bar shows the live position, equity and trade count.

- It starts trading at the bar the replay is on. The bars before that are
  history the strategy can read but not trade, as when you switch a strategy
  on in a live account. Restart rewinds it with the replay and starts over.
- Speed, Pause and Step work as usual: the strategy keeps pace with the replay.
- **Stop Test** ends it and opens the report of what it did so far. Reaching
  the end of the file does the same. The same file played to the end gives
  exactly the backtest's trades, because both run the one loop.

### The strategy file

Ordinary Python with one function in it. `strategies/sma_cross.py` is a working
example to copy.

```python
def signal(bars, pos):
    close = bars["close"]
    if close.size < 50:
        return None                  # not enough history yet
    return 1 if close[-20:].mean() > close[-50:].mean() else -1
```

`bars` is a dict of numpy arrays -- `ts`, `open`, `high`, `low`, `close`,
`vol` -- ending at the bar that has just closed. **There is nothing after it**,
so you cannot trade on a price you would not have known. `pos` is where you
already are: `1` long, `-1` short, `0` flat.

Return the position you *want*: `1`, `-1`, `0`, or `None` to change nothing.
Market Replay works out the orders. **A signal on a bar is filled at the next
bar's open**, never at the close you just saw.

To set the size as well, return `(side, size)`, where `size` multiplies the
`size` rule: `(1, 2)` is "long, at twice the usual". The multiplier is read when
a position is opened and ignored while one is held, so asking for a bigger size
every bar does not churn in and out to get it.

A strategy that only makes sense at one size can carry its own rules:

```python
RULES = """
capital = 10000000
size    = 1 lot
lot size = 100000
"""
```

The tester fills the rules box from that string while the box is untouched, so
the size and the capital cannot be left at the defaults by forgetting to type
them. Anything you type in the box wins.

The file is imported and run with the program's own privileges, exactly as in
every other backtester. Only open a strategy you wrote or trust.

### The rules

One `key = value` a line. `#` starts a comment, `:` works as well as `=`, and
spaces and underscores in a key are the same thing. A line that is not a rule
is reported rather than ignored, so a typo in a stop loss cannot pass quietly.

| rule | default | meaning |
|---|---|---|
| `capital` | 100000 | starting equity |
| `size` | 100% | per trade: a percent of equity, or a fixed quantity if you drop the `%` |
| `stop loss` | 0 | percent from entry; 0 is none |
| `take profit` | 0 | percent from entry; 0 is none |
| `max drawdown` | 0 | percent; trading stops for good when hit; 0 is none |
| `commission` | 0 | percent of the traded value, each side |
| `slippage` | 0 | percent of the price, each side, always against you |
| `spread` | 0 | price units, or a percent with a `%`. Half on each fill, against you. **A file with bid and ask charges its own instead** |
| `lot size` | 0 | units in one lot, so `size = 1 lot` works; 0 is none |
| `max exposure` | 0 | percent of equity one position may be worth. It shrinks the size to fit rather than skipping the trade; 0 is no cap |
| `pnl currency` | quote | `base` divides the profit by the exit price, for a pair that does not pay in the account's currency |
| `long only` | no | `yes` refuses short signals |
| `exit at close` | no | `yes` closes every position at the close of its own bar |
| `no trade` | -- | hours no fill may happen in, e.g. `00:00-05:00 Asia/Kolkata`. Checked at the **fill**, not the signal |
| `max gap` | 0 | bars; a wider hole in the data cancels the order and closes the position before it; 0 is none |
| `max trades` | 0 | stop after this many; 0 is no limit |
| `report timezone` | UTC | zone for the report's hours and the saved CSV. What is stored stays UTC |

`strategies/rules.txt` is a filled-in example.

### Costs

A backtest that charges nothing is the easiest way to believe in an edge that
is not there, so the report prints what it charged on the **Costs charged**
line -- and prints `NONE -- every fill was at the mid` when that is the truth.

A tick file with `bid` and `ask` is cached as the **mid** of the two, because
that is the right mark for a chart. It is the wrong price to trade at: a buyer
pays the ask and a seller gets the bid, so a run off mid bars is half a spread
better than reality going in and half again coming out. The tester reads the
real spread at each bar's opening tick and charges it. One pip on a
100,000-unit position is about ten of the quote currency a round turn, so on a
few thousand trades the cost is easily larger than the result being reported.

A bar file has no quotes to read, so say what the spread was with the `spread`
rule. A rule you typed always wins over the file's own.

### How a trade is filled

- A signal on bar *i* is filled at bar *i+1*'s **open**.
- Slippage always goes against you: a buy pays more, a sell receives less.
- Commission comes off both sides.
- Half the spread comes off each fill, against you.
- A stop or target is checked against each bar's high and low and fills **at
  its own price**, not at the close.
- Unless the bar **opened past the level**. A gap is where you really get out:
  a stop becomes a market order at the open, and a target is a limit, so it
  fills at its price or at the better open, never worse. Weekend gaps in a
  currency pair gaps over every weekend, and a news gap can be many times the
  stop's distance, so a stop that always filled at its own price was inventing
  money.
- If one bar holds both the stop and the target, the **stop** is taken. The bar
  does not say which came first, and the other way flatters the result.
- An open position at the end of the data is closed at the last bar's close.
- A **percent** size scales with the account, so it can only ever approach
  zero: measured, 1,000 falls to 10.05 and keeps trading. Use `max drawdown` to
  stop a run that is merely bleeding. A **fixed** size does not shrink, so a
  losing run takes the equity through zero -- the run stops at the bar that did
  it and says so.

### What you get back

The report names every number and shows the equity curve:

| | |
|---|---|
| Trades | how many, won and lost |
| Win rate | wins as a percent of closed trades |
| Expected value | `win% x average win - loss% x average loss`, per trade |
| Average win / loss | the two halves of that figure |
| Net profit | currency and percent |
| Fees paid | commission, totalled |
| Sharpe ratio | on the equity curve's own returns, annualised from the bar spacing. **No risk-free rate** |
| Costs charged | the spread, commission and slippage actually applied, or `NONE` |
| Winning trade period | the hour in which the most winning trades *closed*, and its share. `report timezone` picks the clock |
| Losing trade period | the same for losing trades |
| Max drawdown | the deepest fall from a peak, percent and currency |
| Drawdown duration | the longest wait from a peak back to it, and whether it ever got back |
| Winning streak | the longest run of consecutive wins |
| Losing streak | the longest run of consecutive losses |

**Save trade log...** and **Save equity curve...** each open a normal save
dialog, so the files go in the folder you pick. Both are CSV, in UTC unless
`report timezone` says otherwise -- and then the header names the zone, because
a column of local times with nothing saying which local is a trap:
the log has a row a trade (side, both times, both prices, quantity, P&L, fee,
bars held, why it closed, equity after), the curve a row a bar.

### Without the window

The runner has no Qt in it, so a strategy can be checked from a terminal:

```
python tester.py strategies/sma_cross.py sample_data/NIFTY_1min.parquet 300 --rules strategies/rules.txt
```

The two paths are the strategy and the data, the number is the bar size in
seconds, and `--rules` is optional.

### Watching it on the chart

The trades are marked on the market's chart: a clay triangle up for a long
entry, down for a short, a green dot for a winning exit and a terracotta dot
for a losing one. They are drawn **only as far as the replay has reached**, so
pressing Play at any speed shows them arrive with the bars they happened on.

Changing the chart's timeframe drops the marks, because the bars they were
found on no longer exist. Run it again on the new timeframe.

### Speed

The run is one pass in time order, on a worker thread, so a long one does not
freeze the window and the status bar counts the bars. Measured on a 500,000-bar
random walk:

| | bars a second | per bar |
|---|---|---|
| the harness alone | 1,401,000 | 0.71 us |
| with the SMA cross above | 252,000 | 3.96 us |

So the cost is your own strategy, not the loop around it: two `mean()` calls
are 3.2 of those 4.0 microseconds. A 90,000-bar file is under half a second; a
10-year minute chart is about 15 seconds.

The marks cost +0.02 ms a frame at 100x, and only show up at 1 day/s
(+1.73 ms), where the window moves 1,440 bars a frame and the chart alone
already costs 7.6 ms.

## Indicators

**Indicators** in the toolbar sets them for every chart, now and for charts
opened later. The **Indicators** button on a chart's own header sets them for
that chart alone and overrides the shared set. Each one takes a period in
bars, like TradingView.

Overlays draw on the price: SMA, EMA, WMA, Bollinger Bands, Donchian Channel,
Keltner Channel, VWAP.

Oscillators each get a pane of their own under the price, stacked in the
order you chose them and all sharing the price chart's time axis. A pane
appears with its indicator and goes away with it, and carries the indicator's
name in its top-left corner.

They get a pane each rather than one shared pane because they do not share a
scale: RSI runs 0 to 100, Hurst 0 to 1 and Drawdown below zero, so the one
with the smaller range would flatten onto the edge.

**Market oscillators:** RSI, MACD, Stochastic, Williams %R, CCI, ATR, ADX,
Momentum, Std Dev, OBV, MFI.

**Rates of change:**

| Indicator | Is |
|---|---|
| `Rate of Change %` | `100 * (close / close[-n] - 1)` -- plain percent change |
| `Rate of Return (log) %` | `100 * ln(close / close[-n])` -- adds up across windows |

**Statistical measures**, all read off the last `n` bars:

| Indicator | Is |
|---|---|
| `Z-Score` | how many standard deviations the close is from its mean |
| `Linear Regression Slope` | least-squares slope, in price per bar |
| `Linear Regression R2` | how much of the move that slope explains, 0 to 1 |
| `Realized Volatility %` | annualised standard deviation of log returns |
| `Sharpe Ratio` | mean log return over its standard deviation, annualised |
| `Return Skew` | lopsidedness of the returns; negative means the tail is down |
| `Return Kurtosis` | fatness of the tails, excess over normal |
| `Return Autocorrelation` | each return against the one before it, -1 to 1 |
| `Hurst Exponent` | 0.5 a random walk, above trends, below reverts |
| `Drawdown %` | how far below the highest close of the last `n` bars |
| `Efficiency Ratio` | net move over the path walked, 1 straight and 0 noise |
| `Percentile Rank` | where the close sits among the last `n`, 0 to 100 |

Realized Volatility and Sharpe annualise with 252 periods and no risk-free
rate, which is right for daily bars and a fixed scale on any other.

Indicators read bars, so a period of 20 means 20 bars of the chart's
timeframe. Turning one on while the tick **Quotes** view is showing moves the
chart to **Candles**, because there is nothing for it to read otherwise.

They are computed over what is on screen plus a run-up, not the whole file, so
the cost follows the window and not the size of the data. They also refresh at
10 Hz rather than with every frame -- seven of them cost 2.8 ms to compute and
all twenty cost 10.6 ms, against a 6.9 ms frame on a 144 Hz screen, and they
move far
too slowly to be worth a frame each. `MARKET_REPLAY_IND_HZ` changes that rate.

## Data

Any of CSV, TSV, Parquet, Feather/Arrow, JSON/JSONL, Excel, plain or `.gz` /
`.zst` compressed. Excel means `.xlsx` and `.xlsm`; `.xls` also needs `xlrd`
and `.ods` needs `odfpy`, and the loader says which one to install. Columns are matched by name, so MT5 exports (`<DATE>`,
`<TIME>`, `<BID>`, `<ASK>`), yfinance (`Date,Open,High,Low,Close,Volume`),
Binance, NSE and most vendor layouts load as-is. Headerless CSV falls back to
column order. Timestamps may be real datetimes, strings, epoch
seconds/ms/us/ns, `YYYYMMDD`, `YYYYMMDDHHMMSS`, or a separate date + time pair.

Bid and ask present -> tick feed: quotes view, and candles built on the fly at
whatever timeframe you pick. Open/high/low/close present -> candles.

**Which price a tick feed replays.** Bid and ask both present -> the mid,
always. Otherwise the last/close column, otherwise whichever side there is.
One rule per file, not per row: an MT5 forex export carries a <LAST> on a
handful of ticks an hour, and following it whenever it appeared put the price
a median 2.65 pips off the book (up to 59) until the next tick corrected it.
The <LAST> column is still loaded and still in the cache.

A column that is empty for the first megabyte of a CSV -- <LAST> and <VOLUME>
in those same exports -- is read as float64 rather than typed from the first
block, which is what the reader does on its own and what used to fail the load
with "CSV conversion error to null" on the first real value in it.

## Very large files

Nothing is held in memory that grows with the file. The first open converts it
once into float64 columns on disk, which are then memory-mapped, and the chart
reads only the bars it draws.

Four things used to scale with the whole file and no longer do.

**Changing the timeframe** re-bucketed every tick. The cache now also writes
second-resolution bars while it converts, and a timeframe change aggregates
those instead -- a column sized by seconds of trading rather than by ticks.
Measured on 12 M synthetic ticks at 120 a second, where the base column is
0.83% of the rows:

| Timeframe | from base bars | from ticks |
|---|---|---|
| 1m | 0.6 ms | 46.2 ms |
| 5m | 0.4 ms | 43.2 ms |
| 1h | 0.3 ms | 42.4 ms |
| 1d | 0.2 ms | 41.1 ms |

The bars that come out are bit-identical to bucketing the ticks, which
`test_engine.py` checks on every timeframe rather than assuming.

**Drawing** handed the chart every bar reached so far, copied, once per chart
per frame. On 4 M ticks spanning 8 years -- 2.58 M one-minute bars -- that was
18.74 ms and 118 MB a frame against a 6.94 ms budget on a 144 Hz screen, so one
chart could not hold a frame whatever else was switched off. It now asks for
the window it draws: 0.01 ms. With **Follow** off the window comes off the
viewbox rather than being the whole file.

**Short timeframes** copied every bar out of the cache into memory. At 1s that
is one bar per second of trading, so ten years of ticks needed about 8 GB held
and more than 10 GB while building, enough to bring down a 16 GB machine. 1s
bars are now the cache's own second bars, read in place, and the bigger passes
work in slices. On 40 M ticks, switching to 1s went from 1.6 s and 968 MB held
(2.3 GB peak) to instant and about nothing; the tester at 1s peaks at 2.3 GB
instead of 3.4 GB. Feather and Arrow input is memory-mapped too, not read whole.

**The first conversion** is one pass over the data at roughly 150 MB/s per
file, run on a worker thread so the window stays live, with the row count
ticking up in the status bar. Files convert in parallel, one worker each.

What this costs: the cache is about as much disk as the data is wide in
float64, plus about 48 bytes per second of trading for the base bars.

What is still linear in the file: that first conversion. It has no resume, so
a 1 TB file is a long uninterrupted wait the first time, and the whole of it is
repeated if the file changes. Measurements above are at 12 M and 4 M ticks;
behaviour at 1 TB is extrapolated from them, not measured.

## Clock modes

- **Independent** (default): every market advances on its own events. Use this
  for files covering different dates or different bar sizes - they all replay
  at a usable pace.
- **Synced**: one simulated instant drives every market, so cross-market timing
  is real. A market whose data starts later stays shut until the clock reaches
  it, exactly as it would live. Switching restarts the replay.

## Speed

Speed is a multiple of real time. At **1x** a one-minute candle takes a real
minute, which is the point of a replay: the market arrives at the pace you
would have traded it. The presets are the sizes worth having -- real time, then
a minute, an hour or a day of market per real second -- and the slider is
logarithmic, so it is fine at the bottom (1x, 1.1x, 1.3x, 1.7x) and reaches a
million times real time at the top.

A shut market is jumped, not waited out. When the next tick is further away
than twenty times the file's mean tick spacing, the clock moves straight to it,
so an overnight or a weekend costs one frame instead of sixteen real hours. A
merely quiet market is not jumped: the wait is the data.

Daily bars at 1x advance one bar a day, which is correct and useless. Press
**1 day/s**, or any speed above it.

**Step** (`S`) always advances exactly one row, whatever the speed, because at
1x a single frame of time is almost nothing.

## Scale

Each file is read once into plain float64 columns on disk and then
memory-mapped, so replaying is slicing an array. There is no per-market read
buffer, Restart does not re-parse anything, and scroll-back reaches the first
row of the file. A market nobody is watching costs a file handle.

Measured on a real NIFTY 500 minute archive: **499 NSE CSVs plus four sample
files, 408 million rows, 19.1 GB**, every market replaying at once on a laptop
(i7, 24 GB, RTX 5050).

| | |
|---|---|
| first import (builds the cache) | 78 s, ~500 MB/s across 16 workers (measured before the timestamp parsing fix; see **Timestamp parsing** below) |
| open after that | **1.1 s**, 141 MB resident |
| Restart all 499 | **41 ms** |

**Frame rate.** The loop runs at the screen's own refresh rate -- 60 Hz on
most panels, 144 on a fast one -- because frames the screen never shows are
data stepping and chart painting thrown away. `MARKET_REPLAY_FPS` overrides
it. The replay speed does not depend on the rate: the clock asks for events a
second, so a slower loop takes bigger steps.

What matters is how often the markets are actually redrawn, so every number
below is measured repaints a second with a live timer, not loop iterations.
499 NIFTY markets replaying flat out in a 1600x900 window, on a 144 Hz screen
(the speed slider at the top, so the frame budget is what limits it, not the clock):

| what is on screen | repaints/s |
|---|---|
| **Wall**, all 499 live | **143** |
| 24 chart windows | **118** |
| 8 chart windows | **104** |
| 8 markets, 8 charts | **125** |

**How many instruments hold 100 fps.** The wall, with the file list cycled to
go past the 499 real ones:

| instruments | GPU wall | QPainter wall |
|---|---|---|
| 499 | 143 | 148 |
| 1000 | **154** | 101 |
| 1500 | **136** | -- |
| 2000 | **103** | -- |
| 2500 | 77 | -- |

**~2000 instruments at 100 fps**, four times the NIFTY 500. Past that the
per-market gather loop and the vertex upload stop fitting in a 7 ms frame.
The display is 165 Hz, which is the ceiling these numbers approach.

Four things got it there, each measured before and after:

| | was | now |
|---|---|---|
| wall repaint rate (it rode the watch list's tick) | 5/s | every frame |
| frame timer | 30 Hz | the screen's rate |
| one chart refresh (a QPainter call per candle, into a QPicture) | 2.32 ms | **0.20 ms** |
| wall paint, 1000 markets (per-market python, then QPainter) | 11.4 ms | **1.9 ms** |

**The cache.** First open of a file converts it; after that it is mapped in
milliseconds.

| | |
|---|---|
| where | `%LOCALAPPDATA%\MarketReplay\cache`, or `$MARKET_REPLAY_CACHE` |
| cost | about the source size (0.96x on the NIFTY 500 archive: 18.3 GB for 19.1 GB of CSV) |
| speed | ~2 ms a file to reopen; build rate depends on the timestamp column, see below |
| staleness | keyed on path, size and mtime; edit a file and it rebuilds |
| reclaiming | delete the folder, it rebuilds on demand |

**Timestamp parsing.** A string date or clock column is read with integer
arithmetic straight off Arrow's buffer, not with pandas. pandas parses object
time strings one at a time: a 3 M-tick `<TIME>` column cost 3.0 M `re.search`
calls and 76% of the whole conversion. Measured on a 151 MB 3 M-tick MT5 CSV,
one core, median of 7 cold builds:

| input | before | after |
|---|---|---|
| `<DATE>`+`<TIME>` strings (MT5, NSE, Dukascopy) | 28 MB/s | **161 MB/s** |
| the same, 4 files on 4 worker threads | 26 MB/s | **239 MB/s** |
| epoch integers, Arrow timestamps, Parquet | unchanged | unchanged |

The parallel row matters more than the single-file one: pandas held the GIL, so
the thread pool in `load()` gave no gain at all (26 MB/s on four workers against
28 on one). The vectorised path releases it, so the pool now scales.

Formats that cannot be read this way fall back to pandas, so nothing stops
loading. Year-first dates only: `DD/MM/YYYY` and `MM/DD/YYYY` need a locale to
tell apart, and a zone suffix needs pandas, so both still take the old path.

Charts repaint round-robin and only while on screen; a chart scrolled out of
view or behind another window costs nothing. Candles are binned to one per
three pixels before drawing, so zooming out stops costing more.

## GPU

**The wall is drawn by the GPU.** It is a `QOpenGLWindow` holding one vertex
buffer: the whole wall goes up as a single array of line segments and is drawn
in three calls (markets up, markets down, the grid). Nothing else needs the card.

Two measurements decided the design. First, the drawing itself: 23k segments
cost QPainter **2.66 ms** and OpenGL **0.17 ms**. Second, and less obvious,
how the GL surface is hosted:

| 23k segments, same main window | repaints/s |
|---|---|
| `QOpenGLWidget` | 85 |
| `QOpenGLWindow` in a window container | **466** |

A `QOpenGLWidget` renders into an FBO that Qt then composites into the
parent's backing store, and that composite costs more than everything else put
together -- it was slower than the CPU wall it replaced. The window container
presents directly. That is why the GPU wall is a window, not a widget.

`python app.py --cpu-wall` forces the QPainter wall; it is also the automatic
fallback when GL will not start, and it is within a few percent of the GPU up
to about 700 instruments. The difference shows at scale: at 1000 instruments,
154 repaints/s against 101.

**Charts stay on the CPU.** The **GPU** toolbar box (or `python app.py --gpu`)
swaps every chart's viewport for an OpenGL one and the status bar names the
card you got, but it measures slower and is off by default:

| charts | CPU raster | OpenGL |
|---|---|---|
| 8 | **3.3 ms** | 12.0 ms |
| 24 | **5.4 ms** | 13.6 ms |

Same composite problem, plus pyqtgraph issuing a draw call per item. Since a
chart refresh is now 0.2 ms, there is nothing left for a card to win back.

**Dual-GPU laptops.** OpenGL goes to whichever adapter Windows has assigned to
`python.exe`, which is the integrated chip unless you say otherwise. To send it
to the discrete card: Settings - System - Display - Graphics, add your
`python.exe`, set High performance. Or:

    reg add "HKCU\Software\Microsoft\DirectX\UserGpuPreferences" /v "<path to python.exe>" /t REG_SZ /d "GpuPreference=2;" /f

That is a Windows setting, not an app setting: it applies to every Python
program, and `reg delete` with the same `/v` undoes it. The wall holds 143
repaints/s on the integrated chip either way.

## Files

| | |
|---|---|
| `loader.py` | format sniffing, column mapping, timestamp parsing, the column cache |
| `engine.py` | memory-mapped feeds, cursors, tick->bar aggregation, the clock |
| `app.py` | Qt UI: watch list, MDI charts, candles, quotes, toolbar |
| `test_engine.py` | engine self-check: `python test_engine.py` |
| `test_ui.py` | UI self-check: `python test_ui.py` |
| `make_samples.py` | sample data generator |
| `icon.py` | draws `marketreplay.ico` at every size Windows asks for |
| env | `MARKET_REPLAY_FPS` (144), `MARKET_REPLAY_WATCH_HZ` (5), `MARKET_REPLAY_CACHE` |
| `indicators.py` | the indicator maths, pandas rolling/ewm over bar arrays |
| `tester.py` | the strategy runner, the rules, the metrics. No Qt, so it runs headless |
| `test_tester.py` | tester self-check: `python test_tester.py` |
| `strategies/` | a worked example strategy and rules file to copy |
| `test_indicators.py` | checks each one against its definition |
| `install.ps1` | Desktop + Start Menu shortcuts for a source copy |
| `MarketReplay.spec` | PyInstaller build: one folder, no Python needed |
| `installer/MarketReplay.iss` | Inno Setup script, makes `MarketReplay-Setup.exe` |
| `.github/workflows/release.yml` | builds the installer and attaches it to a release |

## Known limits

- The cache needs about as much disk as the data it is built from, and the
  first build of a very large file cannot be resumed -- interrupt it and it
  starts over.
- Base bars are one level, a second each. A sub-second chart still re-buckets
  the ticks, and a monthly one still reads every second in the file.
- `.json` and `.xlsx` input is read whole into memory before it is cached.
- Oscillator panes split the window height evenly, so a dozen at once leaves
  each a sliver.
- `Chg %` is against the previous day's close, so a file whose first day is its
  only day shows the change from its own open.
- Adding a file mid-replay in **Synced** mode scans it up to the current clock
  on the UI thread, which can pause the window on a very large file.
  Independent mode does not scan.
- The watch list updates 5 times a second, not every frame: the wall and the
  charts are what the frame rate is spent on. `MARKET_REPLAY_WATCH_HZ` raises
  it, at about 12 fps per extra 5 Hz with 499 markets loaded.
- Past ~2000 instruments the wall drops under 100 fps. The cost left is the
  per-market python loop that gathers each market's closes; a shared ring
  buffer written by the clock would remove it.
