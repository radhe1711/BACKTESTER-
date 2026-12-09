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

print(f"\nall {ok} checks passed")
