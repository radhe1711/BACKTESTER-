"""Self-check: python test_indicators.py"""
import numpy as np
import indicators as I


def bars(n=4000, seed=7):
    r = np.random.default_rng(seed)
    c = 100 * np.exp(np.cumsum(r.normal(0, 0.002, n)))
    spread = np.abs(r.normal(0, 0.3, n))
    return {"open": np.r_[c[0], c[:-1]], "high": c + spread, "low": c - spread,
            "close": c, "vol": r.integers(1, 5000, n).astype("float64")}


b = bars()
c = b["close"]
ok = 0


def check(name, cond):
    global ok
    assert cond, name
    ok += 1
    print("  ok:", name)


# -- every registered indicator returns full-length arrays and some numbers
for name in I.REGISTRY:
    out = I.compute(name, b, I.default_period(name))
    check(f"{name} returns arrays", out and all(
        isinstance(v, np.ndarray) and v.size == c.size for v in out.values()))
    check(f"{name} produces finite values", all(
        np.isfinite(v[-50:]).any() for v in out.values()))

# -- values match their definitions
check("SMA 20 equals a plain mean",
      abs(I.compute("SMA", b, 20)["SMA 20"][-1] - c[-20:].mean()) < 1e-9)

e, a = c[0], 2 / 21
for x in c[1:]:
    e = x * a + e * (1 - a)
check("EMA 20 equals the recursion",
      abs(I.compute("EMA", b, 20)["EMA 20"][-1] - e) < 1e-6)

check("ROC 14 equals the percent change",
      abs(I.compute("Rate of Change %", b, 14)["ROC 14"][-1]
          - 100 * (c[-1] / c[-15] - 1)) < 1e-9)

check("log return 14 equals ln of the ratio",
      abs(I.compute("Rate of Return (log) %", b, 14)["LOGRET 14"][-1]
          - 100 * np.log(c[-1] / c[-15])) < 1e-9)

check("log returns over two windows add up",
      abs(I.compute("Rate of Return (log) %", b, 20)["LOGRET 20"][-1]
          - (I.compute("Rate of Return (log) %", b, 10)["LOGRET 10"][-1]
             + I.compute("Rate of Return (log) %", b, 10)["LOGRET 10"][-11])) < 1e-9)

for nm, lab in (("RSI", "RSI 14"), ("MFI", "MFI 14")):
    v = I.compute(nm, b, 14)[lab]
    v = v[np.isfinite(v)]
    check(f"{nm} stays between 0 and 100", v.min() >= -1e-9 and v.max() <= 100 + 1e-9)

v = I.compute("Stochastic", b, 14)["%K 14"]
v = v[np.isfinite(v)]
check("Stochastic %K stays between 0 and 100", v.min() >= -1e-9 and v.max() <= 100 + 1e-9)

bb = I.compute("Bollinger Bands", b, 20)
check("Bollinger bands are ordered",
      np.all(bb["BB low 20"][-100:] <= bb["BB mid 20"][-100:])
      and np.all(bb["BB mid 20"][-100:] <= bb["BB up 20"][-100:]))

check("ATR is never negative",
      np.nanmin(I.compute("ATR", b, 14)["ATR 14"]) >= 0)

# -- the point of WARMUP: a windowed computation matches a full-history one
print("  --- warmup: windowed vs whole history, last 200 bars")
worst = 0.0
for name in I.REGISTRY:
    n = I.default_period(name)
    full = I.compute(name, b, n)
    lo = c.size - 200
    w = max(0, lo - I.WARMUP(n))
    part = I.compute(name, {k: v[w:] for k, v in b.items()}, n)
    for lab in full:
        f, p = full[lab][lo:], part[lab][lo - w:]
        m = np.isfinite(f) & np.isfinite(p)
        if not m.any():
            continue
        scale = max(np.abs(f[m]).max(), 1e-9)
        err = np.abs(f[m] - p[m]).max() / scale
        worst = max(worst, err)
        assert err < 0.01, f"{name}/{lab} drifts {err:.3%} when windowed"
print(f"  ok: warmup holds every indicator within {worst:.4%}")
ok += 1

# -- a period longer than the data must not explode
check("a period longer than the data gives NaN, not an error",
      not np.isfinite(I.compute("SMA", {k: v[:5] for k, v in b.items()}, 50)["SMA 50"]).any())

check("unknown names return nothing", I.compute("Nope", b, 14) == {})

# -- the statistical set, against the definitions rather than against itself
line = {k: np.arange(500, dtype="float64") * 0.25 + 10 for k in
        ("open", "high", "low", "close")}
line["vol"] = np.ones(500)
check("regression slope of a straight line is its slope",
      abs(I.compute("Linear Regression Slope", line, 30)["LRS 30"][-1] - 0.25) < 1e-9)
check("regression R2 of a straight line is 1",
      abs(I.compute("Linear Regression R2", line, 30)["R2 30"][-1] - 1) < 1e-9)
check("efficiency ratio of a straight line is 1",
      abs(I.compute("Efficiency Ratio", line, 30)["ER 30"][-1] - 1) < 1e-12)
check("a straight line is never in drawdown",
      abs(I.compute("Drawdown %", line, 30)["DD 30"][-1]) < 1e-12)
check("percentile rank at a new high is 100",
      abs(I.compute("Percentile Rank", line, 30)["PCTR 30"][-1] - 100) < 1e-9)

# a slope must not depend on where the window happens to start
shift = {k: v[137:] for k, v in line.items()}
check("regression slope ignores the window offset",
      abs(I.compute("Linear Regression Slope", shift, 30)["LRS 30"][-1]
          - I.compute("Linear Regression Slope", line, 30)["LRS 30"][-1]) < 1e-9)

z = I.compute("Z-Score", b, 20)["Z 20"][-1]
w = c[-20:]
check("Z-Score equals (close - mean) / stdev",
      abs(z - (c[-1] - w.mean()) / w.std()) < 1e-9)

check("drawdown is never positive",
      np.nanmax(I.compute("Drawdown %", b, 60)["DD 60"]) <= 1e-12)
check("percentile rank stays in 0..100",
      np.nanmin(pr := I.compute("Percentile Rank", b, 60)["PCTR 60"]) >= 0
      and np.nanmax(pr) <= 100)
check("autocorrelation stays in -1..1",
      np.nanmax(np.abs(I.compute("Return Autocorrelation", b, 60)["AC1 60"])) <= 1 + 1e-9)
check("realized volatility is never negative",
      np.nanmin(I.compute("Realized Volatility %", b, 20)["RV 20"]) >= 0)

# a random walk is the definition of Hurst 0.5; allow for 4000 bars of noise
h = np.nanmedian(I.compute("Hurst Exponent", b, 100)["HURST 100"])
check(f"Hurst of a random walk is about 0.5 (got {h:.2f})", 0.35 < h < 0.65)

# trending data must read higher than the same data shuffled
tr = 100 + np.cumsum(np.abs(np.random.default_rng(1).normal(0.3, 0.05, 2000)))
trend = {k: tr for k in ("open", "high", "low", "close")}
trend["vol"] = np.ones(2000)
check("Hurst reads higher on a trend than on a random walk",
      np.nanmedian(I.compute("Hurst Exponent", trend, 100)["HURST 100"]) > h)

print(f"\nall {ok} checks passed")
