"""Technical indicators over bar arrays.

Every function takes a dict of float64 arrays -- open, high, low, close, vol --
and a period, and returns {label: array} the same length as the input, NaN
where the indicator is not defined yet.

The arithmetic is pandas rolling/ewm rather than hand-written numpy: it is C
code that is already a dependency, and a correct Wilder smoothing or rolling
standard deviation written here would be a few hundred lines to maintain for
no gain.

Callers pass a slice of the bars, not the whole history, so cost follows what
is on screen.  WARMUP says how many bars of run-up a period needs for the
answer to match a full-history one.
"""
import numpy as np

_pd = None


def pd():
    global _pd
    if _pd is None:
        import pandas
        _pd = pandas
    return _pd


def WARMUP(n):
    """Bars of run-up before a period-n indicator is worth trusting.

    Sized for the slowest thing any of these builds from a period: MACD takes
    an EMA of span 2n+2 and then smooths the result again, so run-up has to
    cover roughly 5 half-lives of that, not of n.  test_indicators.py measures
    the real drift against a full-history run and fails if this is too small.
    """
    return max(150, 15 * n)


REGISTRY = {}                   # name -> (fn, pane, default period)


def ind(name, pane="price", period=14):
    def deco(fn):
        REGISTRY[name] = (fn, pane, period)
        return fn
    return deco


def _s(a):
    return pd().Series(np.asarray(a, dtype="float64"))


def _out(s):
    return np.asarray(s, dtype="float64")


# ---------------------------------------------------------------- overlays

@ind("SMA", "price", 20)
def sma(b, n):
    return {f"SMA {n}": _out(_s(b["close"]).rolling(n).mean())}


@ind("EMA", "price", 20)
def ema(b, n):
    return {f"EMA {n}": _out(_s(b["close"]).ewm(span=n, adjust=False).mean())}


@ind("WMA", "price", 20)
def wma(b, n):
    w = np.arange(1, n + 1, dtype="float64")
    return {f"WMA {n}": _out(_s(b["close"]).rolling(n)
                             .apply(lambda x: np.dot(x, w) / w.sum(), raw=True))}


@ind("Bollinger Bands", "price", 20)
def bbands(b, n):
    c = _s(b["close"])
    m, sd = c.rolling(n).mean(), c.rolling(n).std(ddof=0)
    return {f"BB mid {n}": _out(m), f"BB up {n}": _out(m + 2 * sd),
            f"BB low {n}": _out(m - 2 * sd)}


@ind("Donchian Channel", "price", 20)
def donchian(b, n):
    hi, lo = _s(b["high"]).rolling(n).max(), _s(b["low"]).rolling(n).min()
    return {f"DC up {n}": _out(hi), f"DC low {n}": _out(lo),
            f"DC mid {n}": _out((hi + lo) / 2)}


@ind("Keltner Channel", "price", 20)
def keltner(b, n):
    mid = _s(b["close"]).ewm(span=n, adjust=False).mean()
    rng = _s(_tr(b)).ewm(span=n, adjust=False).mean()
    return {f"KC mid {n}": _out(mid), f"KC up {n}": _out(mid + 2 * rng),
            f"KC low {n}": _out(mid - 2 * rng)}


@ind("VWAP", "price", 20)
def vwap(b, n):
    # Rolling VWAP over n bars, not the session VWAP a broker shows: the feed
    # carries no session boundaries, and a cumulative-from-file-start figure
    # would mean nothing.  shortcut: no daily reset, upgrade when the loader
    # exposes session breaks.
    v = _s(b["vol"]).fillna(0.0)
    tp = (_s(b["high"]) + _s(b["low"]) + _s(b["close"])) / 3
    num, den = (tp * v).rolling(n).sum(), v.rolling(n).sum()
    return {f"VWAP {n}": _out(num / den.replace(0.0, np.nan))}


# ------------------------------------------------------------- oscillators

def _tr(b):
    h, l, pc = _s(b["high"]), _s(b["low"]), _s(b["close"]).shift(1)
    return pd().concat([h - l, (h - pc).abs(), (l - pc).abs()], axis=1).max(axis=1)


@ind("RSI", "osc", 14)
def rsi(b, n):
    d = _s(b["close"]).diff()
    up = d.clip(lower=0).ewm(alpha=1 / n, adjust=False).mean()
    dn = (-d).clip(lower=0).ewm(alpha=1 / n, adjust=False).mean()
    return {f"RSI {n}": _out(100 - 100 / (1 + up / dn.replace(0.0, np.nan)))}


@ind("MACD", "osc", 12)
def macd(b, n):
    c = _s(b["close"])
    line = c.ewm(span=n, adjust=False).mean() - c.ewm(span=n * 2 + 2, adjust=False).mean()
    sig = line.ewm(span=9, adjust=False).mean()
    return {"MACD": _out(line), "Signal": _out(sig), "Hist": _out(line - sig)}


@ind("Stochastic", "osc", 14)
def stoch(b, n):
    hi, lo = _s(b["high"]).rolling(n).max(), _s(b["low"]).rolling(n).min()
    k = 100 * (_s(b["close"]) - lo) / (hi - lo).replace(0.0, np.nan)
    return {f"%K {n}": _out(k), "%D": _out(k.rolling(3).mean())}


@ind("Williams %R", "osc", 14)
def willr(b, n):
    hi, lo = _s(b["high"]).rolling(n).max(), _s(b["low"]).rolling(n).min()
    return {f"%R {n}": _out(-100 * (hi - _s(b["close"])) / (hi - lo).replace(0.0, np.nan))}


@ind("CCI", "osc", 20)
def cci(b, n):
    tp = (_s(b["high"]) + _s(b["low"]) + _s(b["close"])) / 3
    md = (tp - tp.rolling(n).mean()).abs().rolling(n).mean()
    return {f"CCI {n}": _out((tp - tp.rolling(n).mean()) / (0.015 * md.replace(0.0, np.nan)))}


@ind("ATR", "osc", 14)
def atr(b, n):
    return {f"ATR {n}": _out(_s(_tr(b)).ewm(alpha=1 / n, adjust=False).mean())}


@ind("ADX", "osc", 14)
def adx(b, n):
    h, l = _s(b["high"]), _s(b["low"])
    up, dn = h.diff(), -l.diff()
    plus = up.where((up > dn) & (up > 0), 0.0)
    minus = dn.where((dn > up) & (dn > 0), 0.0)
    a = _s(_tr(b)).ewm(alpha=1 / n, adjust=False).mean().replace(0.0, np.nan)
    pdi = 100 * plus.ewm(alpha=1 / n, adjust=False).mean() / a
    mdi = 100 * minus.ewm(alpha=1 / n, adjust=False).mean() / a
    dx = 100 * (pdi - mdi).abs() / (pdi + mdi).replace(0.0, np.nan)
    return {f"ADX {n}": _out(dx.ewm(alpha=1 / n, adjust=False).mean()),
            "+DI": _out(pdi), "-DI": _out(mdi)}


@ind("Momentum", "osc", 10)
def momentum(b, n):
    return {f"MOM {n}": _out(_s(b["close"]).diff(n))}


@ind("Std Dev", "osc", 20)
def stdev(b, n):
    return {f"STDDEV {n}": _out(_s(b["close"]).rolling(n).std(ddof=0))}


@ind("OBV", "osc", 20)
def obv(b, n):
    # Rolling over n bars for the same reason as VWAP: a running total from the
    # first bar of the file has no meaningful zero.
    v = _s(b["vol"]).fillna(0.0)
    signed = v * np.sign(_s(b["close"]).diff().fillna(0.0))
    return {f"OBV {n}": _out(signed.rolling(n).sum())}


@ind("MFI", "osc", 14)
def mfi(b, n):
    tp = (_s(b["high"]) + _s(b["low"]) + _s(b["close"])) / 3
    flow = tp * _s(b["vol"]).fillna(0.0)
    d = tp.diff()
    pos = flow.where(d > 0, 0.0).rolling(n).sum()
    neg = flow.where(d < 0, 0.0).rolling(n).sum()
    return {f"MFI {n}": _out(100 - 100 / (1 + pos / neg.replace(0.0, np.nan)))}


# ------------------------------------------------------- mathematical rates

@ind("Rate of Change %", "osc", 14)
def roc(b, n):
    c = _s(b["close"])
    return {f"ROC {n}": _out(100 * (c / c.shift(n).replace(0.0, np.nan) - 1))}


@ind("Rate of Return (log) %", "osc", 14)
def logret(b, n):
    c = _s(b["close"])
    # Log return, so returns over consecutive windows add up; simple % change
    # is the "Rate of Change %" entry above.
    r = np.log(np.asarray(c, dtype="float64") / np.asarray(c.shift(n), dtype="float64"))
    return {f"LOGRET {n}": r * 100}


# ------------------------------------------------- statistical / mathematical
# These describe the shape of the returns rather than the level of the price:
# how far from normal the last bar is, which way the line leans, how rough the
# path was, whether the walk trends or reverts.  All of them read only the
# trailing n bars, which is what lets the chart compute them on a window.

ANNUAL = 252.0      # periods a year used by the two annualised measures below


def _lsq(c, n):
    """(slope, r2) of a least-squares line through each trailing window of n.

    Written out of four rolling sums rather than rolling().apply(), which
    would call back into Python once per bar per indicator -- the chart
    recomputes on a window several times a second.  x inside a window is
    j - (i - n + 1), so sum(x*y) comes out of sum(j*y) and sum(y).
    """
    p = pd()
    j = p.Series(np.arange(c.size, dtype="float64"), index=c.index)
    s1 = c.rolling(n).sum()
    sxy = (j * c).rolling(n).sum() - (j - n + 1) * s1
    syy = (c * c).rolling(n).sum()
    sx = n * (n - 1) / 2.0
    sxx = (n - 1) * n * (2 * n - 1) / 6.0
    den = float(n * sxx - sx * sx)
    if den == 0.0:                      # n == 1: a single point has no slope
        return c * np.nan, c * np.nan
    num = n * sxy - sx * s1
    tss = (n * syy - s1 * s1).replace(0.0, np.nan)
    return num / den, (num * num) / (den * tss)


@ind("Z-Score", "osc", 20)
def zscore(b, n):
    """How many standard deviations the close sits from its own mean."""
    c = _s(b["close"])
    sd = c.rolling(n).std(ddof=0).replace(0.0, np.nan)
    return {f"Z {n}": _out((c - c.rolling(n).mean()) / sd)}


@ind("Linear Regression Slope", "osc", 20)
def lr_slope(b, n):
    """Least-squares slope of the close over n bars, in price per bar."""
    return {f"LRS {n}": _out(_lsq(_s(b["close"]), n)[0])}


@ind("Linear Regression R2", "osc", 20)
def lr_r2(b, n):
    """How much of the move that slope explains: 1 a straight line, 0 noise."""
    return {f"R2 {n}": _out(_lsq(_s(b["close"]), n)[1])}


@ind("Realized Volatility %", "osc", 20)
def realized_vol(b, n):
    """Annualised standard deviation of log returns, in percent.

    shortcut: 252 periods a year is right for daily bars and a fixed scale on
    any other; pass the feed's timeframe in if a per-timeframe figure is ever
    wanted.
    """
    r = np.log(_s(b["close"])).diff()
    return {f"RV {n}": _out(r.rolling(n).std(ddof=0) * np.sqrt(ANNUAL) * 100)}


@ind("Sharpe Ratio", "osc", 60)
def sharpe(b, n):
    """Mean log return over its own standard deviation, annualised.

    shortcut: no risk-free rate, and the same 252 as Realized Volatility.
    """
    r = np.log(_s(b["close"])).diff()
    sd = r.rolling(n).std(ddof=0).replace(0.0, np.nan)
    return {f"SHARPE {n}": _out(r.rolling(n).mean() / sd * np.sqrt(ANNUAL))}


@ind("Return Skew", "osc", 60)
def ret_skew(b, n):
    """Lopsidedness of the last n returns: negative means the tail is down."""
    return {f"SKEW {n}": _out(_s(b["close"]).pct_change().rolling(n).skew())}


@ind("Return Kurtosis", "osc", 60)
def ret_kurt(b, n):
    """Fatness of the tails, excess over normal: 0 is normal, higher jumps more."""
    return {f"KURT {n}": _out(_s(b["close"]).pct_change().rolling(n).kurt())}


@ind("Return Autocorrelation", "osc", 60)
def ret_autocorr(b, n):
    """Correlation of each return with the one before it.

    Above zero the moves follow through, below zero they snap back.
    """
    r = _s(b["close"]).pct_change()
    return {f"AC1 {n}": _out(r.rolling(n).corr(r.shift(1)))}


@ind("Hurst Exponent", "osc", 100)
def hurst(b, n):
    """0.5 a random walk, above it trends, below it reverts.

    From the variance ratio of log returns at two horizons: the spread of a
    k-bar return grows as k**H, so comparing one bar against n//4 gives H
    directly.  The full rescaled-range ladder would need a Python pass per
    window for an answer this one tracks closely.
    """
    lc = np.log(_s(b["close"]))
    k = max(2, n // 4)
    s1 = lc.diff().rolling(n).std(ddof=0).replace(0.0, np.nan)
    sk = lc.diff(k).rolling(n).std(ddof=0)
    return {f"HURST {n}": _out(np.log(sk / s1) / np.log(k))}


@ind("Drawdown %", "osc", 60)
def drawdown(b, n):
    """How far below the highest close of the last n bars the price now sits."""
    c = _s(b["close"])
    return {f"DD {n}": _out(100 * (c / c.rolling(n).max().replace(0.0, np.nan) - 1))}


@ind("Efficiency Ratio", "osc", 20)
def efficiency(b, n):
    """Net move divided by the path walked to get there: 1 straight, 0 noise."""
    c = _s(b["close"])
    path = c.diff().abs().rolling(n).sum().replace(0.0, np.nan)
    return {f"ER {n}": _out((c - c.shift(n)).abs() / path)}


@ind("Percentile Rank", "osc", 60)
def pct_rank(b, n):
    """Where the close sits among the last n closes, 0 to 100."""
    return {f"PCTR {n}": _out(100 * _s(b["close"]).rolling(n).rank(pct=True))}


def compute(name, bars, n):
    """{label: array} for one indicator, or {} if the name is unknown."""
    entry = REGISTRY.get(name)
    if entry is None:
        return {}
    return entry[0](bars, max(1, int(n)))


def pane_of(name):
    e = REGISTRY.get(name)
    return e[1] if e else "price"


def default_period(name):
    e = REGISTRY.get(name)
    return e[2] if e else 14
