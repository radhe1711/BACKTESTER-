"""Generate sample datasets in several formats/layouts: python make_samples.py [--big]"""
import os
import sys
import numpy as np
import pandas as pd

OUT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "sample_data")


def walk(n, start, vol, seed):
    r = np.random.default_rng(seed)
    return start * np.exp(np.cumsum(r.normal(0, vol, n) - vol * vol / 2))


def ohlc(price, step):
    o = price
    c = np.roll(price, -1)
    c[-1] = price[-1]
    noise = np.abs(np.random.default_rng(7).normal(0, step, price.size))
    return o, np.maximum(o, c) + noise, np.minimum(o, c) - noise, c


def main(big=False):
    os.makedirs(OUT, exist_ok=True)

    # 1. MT5-style tick CSV: <DATE>,<TIME>,<BID>,<ASK>,<LAST>,<VOLUME>
    n = 120_000
    t0 = pd.Timestamp("2024-03-04 08:00:00")
    ts = t0 + pd.to_timedelta(np.cumsum(np.random.default_rng(1).exponential(0.4, n)), "s")
    mid = walk(n, 1.0865, 2e-5, 2)
    half = 0.00005
    pd.DataFrame({"<DATE>": ts.strftime("%Y.%m.%d"), "<TIME>": ts.strftime("%H:%M:%S.%f").str[:-3],
                  "<BID>": np.round(mid - half, 5), "<ASK>": np.round(mid + half, 5),
                  "<LAST>": np.round(mid, 5),
                  "<VOLUME>": np.random.default_rng(3).integers(1, 20, n)}
                 ).to_csv(f"{OUT}/EURUSD_ticks.csv", index=False)

    # 2. 1-minute bars, Parquet, real timestamp column
    n = 90_000
    ts = pd.date_range("2024-01-01 09:15", periods=n, freq="1min")
    p = walk(n, 22000, 4e-4, 4)
    o, h, l, c = ohlc(p, 3.0)
    pd.DataFrame({"timestamp": ts, "open": o, "high": h, "low": l, "close": c,
                  "volume": np.random.default_rng(5).integers(100, 9000, n)}
                 ).to_parquet(f"{OUT}/NIFTY_1min.parquet", index=False)

    # 3. Daily bars, yfinance-style CSV with a Date string column
    n = 2600
    ts = pd.bdate_range("2014-01-01", periods=n)
    p = walk(n, 900, 0.015, 6)
    o, h, l, c = ohlc(p, 4.0)
    pd.DataFrame({"Date": ts.strftime("%Y-%m-%d"), "Open": o, "High": h, "Low": l,
                  "Close": c, "Adj Close": c,
                  "Volume": np.random.default_rng(8).integers(1e5, 9e6, n)}
                 ).to_csv(f"{OUT}/RELIANCE_daily.csv", index=False)

    # 4. Epoch-millisecond ticks, no header, semicolon separated
    n = 60_000
    ms = (pd.Timestamp("2024-03-04 08:00:00").value // 10**6
          + np.cumsum(np.random.default_rng(9).integers(50, 900, n)))
    p = walk(n, 68000, 1e-4, 10)
    pd.DataFrame({0: ms, 1: np.round(p - 2, 1), 2: np.round(p + 2, 1),
                  3: np.random.default_rng(11).integers(1, 5, n)}
                 ).to_csv(f"{OUT}/BTCUSD_ticks.csv", index=False, header=False, sep=";")

    if big:
        n = 20_000_000
        ts = pd.Timestamp("2020-01-01").value // 10**9 + np.arange(n, dtype="int64")
        p = walk(n, 100, 2e-5, 12)
        o, h, l, c = ohlc(p, 0.01)
        pd.DataFrame({"time": ts, "open": o, "high": h, "low": l, "close": c,
                      "volume": np.full(n, 10)}
                     ).to_parquet(f"{OUT}/BIG_1s.parquet", index=False)

    for f in sorted(os.listdir(OUT)):
        print(f"{f:28s} {os.path.getsize(os.path.join(OUT, f))/1e6:8.1f} MB")


if __name__ == "__main__":
    main(big="--big" in sys.argv)
