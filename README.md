# Market Replay

Replays historical market data the way the market produced it: one window per
market, all running at once, from real time up to a million times it. A
5-minute file takes five minutes to form a candle. A tick file plays every tick
with its own gap before the next. Written in Rust.

![499 markets replaying at once](docs/wall.png)

*499 markets of minute bars (made-up prices) replaying together on the Wall,
which is what you land on when you open more files than fit as charts.*

## Download

**[Get the installer from the latest release][latest]** -- `MarketReplay-Setup-*.exe`,
Windows, 64-bit. Run it and the program is installed: nothing else is needed.
Remove it from Settings > Apps like any other program.

[latest]: https://github.com/radhe1711/BACKTESTER-/releases/latest

Or build it, with [Rust](https://rustup.rs) and a Python 3.11 or newer that has
numpy (only strategies use it):

```
cargo run --release -- data\EURUSD.csv data\NIFTY.parquet
```

Files are optional. `--light` gives the same colours in daylight.

## Controls

| | |
|---|---|
| Ctrl+O | add data files, also mid-replay; or drop them on the window |
| Ctrl+Shift+O / Ctrl+S | open / save a workspace |
| Ctrl+T | Tester: run a strategy file on one market |
| Ctrl+I | indicators for every chart |
| Space | play / pause |
| S | one more tick or bar |
| R | rewind every market |
| Speed | 1x to 1,000,000x real time, with 1x, 1 min/s, 1 hr/s and 1 day/s as presets |
| Clock | Independent or Synced (see below) |
| Mouse wheel on a chart | zoom |
| Drag a chart | look back; double-click to follow the newest bar again |
| View, per tick chart | Quotes (every bid and ask) or Candles, built from the ticks as they arrive |
| Timeframe, per chart | the file's own to start with, or any larger one |
| Ctrl+W | the watch list; double-click a market to chart it |
| Ctrl+G | the Wall, every market as one line; double-click a cell to chart it |

## How the replay runs

**On the file's own timeframe.** A chart opens on the bars the file holds, or
on every tick if it holds ticks. **View** turns a tick chart into candles. Larger timeframes are built from those.

**In real time.** At 1x a second of market takes a second. A 5-minute candle
takes 5 minutes to form, and a tick arrives as long after the last one as it
did on the day.

**Inside a bar the path is an estimate.** A bar file says where a candle
opened, how far it went and where it closed, but not in what order. The candle
travels from the open to the nearer end, to the other end, to the close. The
finished bar is exactly the file's. Tick files have no such guess in them.

**A shut market is jumped.** On a tick file that is a silence of more than ten
minutes and more than twenty times the usual gap. On a bar file it is more than
an hour with no bars, or a missing bar on slower ones. So a night or a weekend
costs one frame. A merely quiet market is waited for.

**Step** always moves one row, whatever the speed.

- **Independent** clock (default): every market plays from its own start. For
  files covering different dates.
- **Synced**: one instant drives every market. One whose data starts later stays
  shut until the clock reaches it. Switching restarts the replay.

## Workspaces

A `.mrw` file holds the open files, the indicators, the speed, the clock and
every chart's timeframe. It is plain JSON with paths in it, not data. Files that
have moved are named and the rest still opens. Ones saved by the Python versions
(0.7.0 and before) open too.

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

The file runs with the program's own privileges, exactly as in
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
| `trailing stop` | 0 | percent from the best price since entry; 0 is none |
| `max drawdown` | 0 | percent; trading stops for good when hit; 0 is none |
| `commission` | 0 | percent of the traded value, each side |
| `slippage` | 0 | percent of the price, each side, always against you |
| `spread` | 0 | price units, or a percent with a `%`. Half on each fill, against you. **A file with bid and ask charges its own instead** |
| `latency` | 0 | milliseconds from a signal to its fill, on tick files |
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
line -- and prints `NONE: filled at the mid` when that is the truth.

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
- **On a tick file** the ticks inside the bar settle it: whichever level was
  reached first is the one that fills, a stop at the first tick through it.
- On a bar file, if one bar holds both the stop and the target, the **stop** is
  taken. The bar does not say which came first, and the other way flatters the
  result.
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
| Buy and hold | what holding the market did over the same bars |
| Growth a year | the net return, compounded yearly |
| Best / worst trade, Average holding, Time in the market | |
| Profit factor | money won over money lost |
| System quality (SQN) | average trade over its spread, times the root of the count |
| Sortino / Calmar ratio | return over downside swings / over the worst drawdown |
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

```
backtest strategies/sma_cross.py NIFTY_1min.parquet 300 --rules strategies/rules.txt --trades out.csv
```

The strategy, the data, and the bar size in seconds (the file's own if left out,
0 for every tick). `backtest.exe` is installed beside the program.

### Watching it on the chart

The trades are marked on the market's chart: a clay triangle up for a long
entry, down for a short, a green dot for a winning exit and a terracotta one for
a losing exit, **only as far as the replay has reached**. They show on the
timeframe the test ran on.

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

A period of 20 means 20 bars of the chart's timeframe, or 20 ticks on a tick
chart.

They are computed over what is on screen plus a run-up, not the whole file.

## Data

Any of CSV, TSV, Parquet, Feather/Arrow, JSON/JSONL and Excel (`.xlsx`, `.xls`,
`.ods`), plain or compressed as `.gz`, `.zst`, `.bz2` or `.lz4`. Columns are
matched by name, so MT5 exports, yfinance, Binance, NSE and most vendor layouts
load as they are. Headerless CSV falls back to column order.

Times may be dates written most ways, epoch seconds, ms, us or ns,
`YYYYMMDDHHMMSS`, or a date and a time column. For `03/04/2024` the file as a
whole decides which is the day: a 13 or more in either place, or else the
reading that keeps its rows close together.

Bid and ask present means ticks. Their **mid** is replayed, always: an MT5 forex
export carries a `<LAST>` on a handful of ticks an hour, a median 2.65 pips off
the book.

**The cache.** The first open of a file turns it into plain columns on disk, and
from then on it is mapped, not read, so memory does not grow with the file.

| | |
|---|---|
| where | `%LOCALAPPDATA%\MarketReplay\cache`, or `$MARKET_REPLAY_CACHE` |
| cost | about the size of the source |
| staleness | keyed on path, size and time saved; edit a file and it rebuilds |
| reclaiming | delete the folder, it rebuilds on demand |

It is the same cache the Python versions wrote, so nothing is converted again.

## Speed

Measured on a 4-core cloud machine with made-up data already in the disk cache:

| | |
|---|---|
| 10 million MT5 ticks, 440 MB CSV, first open | 0.9 s (0.7.0: 4.5 s) |
| 499 minute files, 15 million bars, 934 MB CSV, first open | 2.3 s |
| the same 499 again, to being on screen | 0.05 s |
| working out one frame, 499 markets on the Wall at 1 hr/s | 1.5 ms |
| backtest of `sma_cross.py` on every tick | 167,000 ticks a second |

A backtest is as fast as your `signal` function: that is Python, and nearly all
of the time.

## Files

| | |
|---|---|
| `src/loader.rs`, `src/times.rs` | formats, columns, timestamps, the cache |
| `src/engine.rs` | feeds, forming candles, larger timeframes, the clock |
| `src/tester.rs`, `src/strategy.rs` | the rules, fills and report; running the `.py` |
| `src/indicators.rs` | the indicators |
| `src/ui/` | the window |
| `src/bin/backtest.rs` | the tester without a window |
| `tests/` | `cargo test`; `SHOTS=folder` keeps pictures of the window test |
| `installer/`, `.github/workflows/release.yml` | the Windows installer |

## Known limits

- The first conversion of a file cannot be resumed. Interrupted, it starts over.
- `.json` and Excel files are read whole into memory before they are cached.
- Indicator panes split a chart evenly, so a dozen at once leaves each a sliver.
- `Chg %` is against the previous day's close, or the first price on a file's
  first day.
