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
