"""Format-agnostic streaming market-data loader.

Reads CSV / TSV / Parquet / Feather / JSON / Excel (compressed or not) as a
forward-only stream of batches, so file size never bounds memory.  Columns are
matched by name against common vendor spellings (MT5 <DATE>/<BID>, NSE, Dukascopy,
Binance, yfinance ...), with a positional fallback for headerless CSV.

Each batch is a dict of float64 numpy arrays: always "ts" (epoch seconds) plus
whichever of open/high/low/close/vol/bid/ask/bidsz/asksz exist.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import threading

import numpy as np
import pyarrow as pa

# A prefetched batch is held in memory per open market, so these are sized for
# "500 markets at once", not for "one file as fast as possible": 64k rows x 6
# columns is 3 MB a market, which is 1.5 GB of prefetch across a NIFTY 500 load.
BATCH = 1 << 13
BLOCK = 1 << 20          # CSV read block
SNIFF = 1 << 18          # ... but only this much to work out the columns
# BLOCK is also what the cache build uses.  Bigger bites sound better -- fewer
# trips through Python -- but measured on a 151 MB tick CSV, 4/8/16 MB blocks
# ran 130/124/115 MB/s against 153 at 1 MB (median of 7): a batch's float64
# columns stop fitting in cache and every vectorised pass over them re-reads
# from memory.  Left at 1 MB deliberately.

_NON_ALNUM = re.compile(r"[^a-z0-9]")


def _norm(name) -> str:
    return _NON_ALNUM.sub("", str(name).lower())


ALIASES = {
    "ts": ("timestamp", "datetime", "datetimeutc", "dateandtime", "time", "date",
           "ts", "epoch", "epochtime", "unixtime", "unix", "t", "gmttime",
           "localtime", "opentime", "bartime", "candletime", "tradetime",
           "exchangetime", "timeutc", "index"),
    "open": ("open", "o", "openprice", "op"),
    "high": ("high", "h", "highprice", "hi"),
    "low": ("low", "l", "lowprice", "lo"),
    "close": ("close", "c", "closeprice", "last", "lastprice", "lasttradedprice",
              "price", "ltp", "settle", "adjclose", "closeadj", "tradeprice", "mid"),
    "vol": ("volume", "vol", "v", "tickvol", "tickvolume", "realvolume", "qty",
            "quantity", "size", "basevolume", "tradedqty", "lastsize", "turnover"),
    "bid": ("bid", "bidprice", "bestbid", "b", "bid1", "bidpx", "bp", "bidopen"),
    "ask": ("ask", "askprice", "bestask", "a", "ask1", "askpx", "ap", "offer",
            "offerprice", "bestoffer", "askopen"),
    "bidsz": ("bidsize", "bidvolume", "bidqty", "bidvol", "bsize", "bidsz"),
    "asksz": ("asksize", "askvolume", "askqty", "askvol", "asize", "asksz"),
}
VALUE_ROLES = ("open", "high", "low", "close", "vol", "bid", "ask", "bidsz", "asksz")

POSITIONAL = {
    2: ("ts", "close"),
    3: ("ts", "close", "vol"),
    4: ("ts", "bid", "ask", "vol"),
    5: ("ts", "open", "high", "low", "close"),
}


def map_columns(names):
    """-> (kind, ts_spec, {role: column}).  ts_spec is a name, a (date, time) pair, or None."""
    nm = {}
    for n in names:
        nm.setdefault(_norm(n), n)

    def pick(role):
        for a in ALIASES[role]:
            if a in nm:
                return nm[a]
        return None

    d, t = nm.get("date"), nm.get("time")
    ts = (d, t) if (d and t and d != t) else pick("ts")
    cols = {r: pick(r) for r in VALUE_ROLES}
    cols = {k: v for k, v in cols.items() if v}
    if all(cols.get(k) for k in ("open", "high", "low", "close")):
        kind = "ohlc"
    elif cols.get("bid") and cols.get("ask"):
        kind = "tick"
    elif cols.get("close"):
        kind = "tick"
    else:
        raise ValueError("no price columns recognised in: " + ", ".join(map(str, names)))
    return kind, ts, cols


# ---------------------------------------------------------------- timestamps

def ts_mode(arr):
    t = arr.type
    if pa.types.is_timestamp(t) or pa.types.is_date32(t) or pa.types.is_date64(t):
        return "arrow"
    if pa.types.is_integer(t) or pa.types.is_floating(t):
        x = np.asarray(arr.to_numpy(zero_copy_only=False), dtype="float64")
        x = x[np.isfinite(x)]
        if x.size == 0:
            return "epoch_s"
        m = float(np.max(np.abs(x)))
        if 1.9e7 <= m < 2.2e7:
            return "yyyymmdd"
        if 1.9e13 <= m < 2.2e13:
            return "yyyymmddhhmmss"
        if m < 1e11:
            return "epoch_s"
        if m < 1e14:
            return "epoch_ms"
        if m < 1e17:
            return "epoch_us"
        return "epoch_ns"
    return "str"


def time_mode(arr):
    t = arr.type
    if pa.types.is_time32(t) or pa.types.is_time64(t):
        return "arrow_time"
    if pa.types.is_integer(t) or pa.types.is_floating(t):
        x = np.asarray(arr.to_numpy(zero_copy_only=False), dtype="float64")
        x = x[np.isfinite(x)]
        m = float(np.max(np.abs(x))) if x.size else 0.0
        return "int_sec" if m <= 86400 else "int_hhmmss"
    return "str_time"


def _pd():
    import pandas as pd
    return pd


# asi8 is in whatever resolution pandas parsed, and that is not always ns:
# pandas 3.0 hands back datetime64[us] for "2024.03.04" where 2.x gave ns, so a
# hardcoded /1e9 put every string-dated file in 1970 -- silently, because the
# monotonic clamp in build_cache then flattened the resulting disorder instead
# of raising.  Divide by the unit the index actually carries.
_UNIT_PER_S = {"s": 1.0, "ms": 1e3, "us": 1e6, "ns": 1e9}


def _parse_dt(values, fmt=None):
    pd = _pd()
    idx = pd.DatetimeIndex(pd.to_datetime(values, errors="coerce", utc=True, format=fmt))
    out = idx.asi8.astype("float64")
    out[idx.isna()] = np.nan
    return out / _UNIT_PER_S.get(getattr(idx, "unit", "ns"), 1e9)


# ------------------------------------------------------------- fast timestamps
# pandas parses object time strings one at a time: to_timedelta on a 3 M-tick
# <TIME> column issued 3.0 M re.search calls and took 6.4 s of an 8.4 s
# conversion -- 76% of it.  A broker clock column is fixed-width ASCII, so the
# digits can be read straight out of Arrow's values buffer with integer maths
# and nothing per row.  Dates in the same column family get the same treatment
# below.  Anything not uniform ASCII of a shape these recognise returns None
# and falls back to pandas unchanged, so odd vendors still load.

def _ascii_block(arr):
    """-> (n, width) uint8 view of a string column whose values are all one
    width, else None.  Zero-copy: this is Arrow's own values buffer."""
    if isinstance(arr, pa.ChunkedArray):
        if arr.num_chunks != 1:
            return None
        arr = arr.chunk(0)
    if not (pa.types.is_string(arr.type) or pa.types.is_large_string(arr.type)):
        return None
    n = len(arr)
    if n == 0 or arr.null_count:
        return None
    wide = pa.types.is_large_string(arr.type)
    idt = np.int64 if wide else np.int32
    _, obuf, vbuf = arr.buffers()[:3]
    if obuf is None or vbuf is None:
        return None
    offs = np.frombuffer(obuf, dtype=idt, count=n + 1,
                         offset=arr.offset * (8 if wide else 4))
    w = int(offs[1]) - int(offs[0])
    if w <= 0 or not np.array_equal(offs - offs[0],
                                    np.arange(n + 1, dtype=idt) * w):
        return None
    raw = np.frombuffer(vbuf, dtype=np.uint8, count=w * n, offset=int(offs[0]))
    return raw.reshape(n, w)


def _digits(m, a, b):
    """Columns [a, b) of an ASCII block as int64, or None if any byte is not 0-9."""
    out = np.zeros(m.shape[0], dtype="int64")
    for c in range(a, b):
        d = m[:, c].astype("int64")
        d -= 48
        if int(d.min()) < 0 or int(d.max()) > 9:
            return None
        out *= 10
        out += d
    return out


def _day_seconds_ascii(arr):
    """HH:MM[:SS[.frac]] -> float64 seconds of day, vectorised; None if not that shape."""
    m = _ascii_block(arr)
    return None if m is None else _day_seconds_block(m)


def _day_seconds_block(m):
    """As above, on an already-extracted ASCII block (so a date-time column can
    hand over everything after its separator)."""
    n, w = m.shape
    if w < 4:
        return None
    first = m[0]
    colons = np.flatnonzero(first == 58)              # ':'
    if colons.size not in (1, 2) or not bool(np.all(m[:, colons] == 58)):
        return None
    h_end = int(colons[0])
    if h_end not in (1, 2):
        return None
    hh = _digits(m, 0, h_end)
    mm = None if hh is None else _digits(m, h_end + 1, h_end + 3)
    if mm is None:
        return None
    total = hh * 3600 + mm * 60
    if colons.size == 1:
        return total.astype("float64") if w == h_end + 3 else None
    s_at = int(colons[1]) + 1
    if s_at != h_end + 4:
        return None
    ss = _digits(m, s_at, s_at + 2)
    if ss is None:
        return None
    total = total + ss
    tail = w - (s_at + 2)
    if tail == 0:
        return total.astype("float64")
    sep = int(first[s_at + 2])
    if sep not in (46, 44) or not bool(np.all(m[:, s_at + 2] == sep)):   # '.' ','
        return None
    frac = _digits(m, s_at + 3, w)
    if frac is None:
        return None
    return total.astype("float64") + frac / (10.0 ** (w - (s_at + 3)))


_DATE_SEPS = (45, 46, 47)      # - . /


def _ymd_to_days(y, mo, d):
    """Civil date -> days since 1970-01-01, vectorised (Hinnant's days_from_civil).
    Exact integer arithmetic, so no 1970 surprises from float rounding."""
    y = y.astype("int64") - (mo <= 2)
    era = np.where(y >= 0, y, y - 399) // 400
    yoe = y - era * 400
    mp = np.where(mo > 2, mo - 3, mo + 9)
    doy = (153 * mp + 2) // 5 + d - 1
    doe = yoe * 365 + yoe // 4 - yoe // 100 + doy
    return era * 146097 + doe - 719468


def _epoch_seconds_ascii(arr):
    """YYYY[sep]MM[sep]DD[(space|T)HH:MM[:SS[.frac]]] -> epoch seconds, vectorised.

    Year-first only: DD/MM/YYYY and MM/DD/YYYY cannot be told apart without a
    locale, so those still go to pandas.  Anything with a zone suffix is
    rejected too -- pandas owns offsets.
    """
    m = _ascii_block(arr)
    if m is None:
        return None
    n, w = m.shape
    first = m[0]
    if w < 8:
        return None
    y = _digits(m, 0, 4)
    if y is None:
        return None
    if int(first[4]) in _DATE_SEPS:
        sep = int(first[4])
        if (w < 10 or int(first[7]) != sep
                or not bool(np.all(m[:, 4] == sep)) or not bool(np.all(m[:, 7] == sep))):
            return None
        mo, dy, end = _digits(m, 5, 7), _digits(m, 8, 10), 10
    else:
        mo, dy, end = _digits(m, 4, 6), _digits(m, 6, 8), 8
    if mo is None or dy is None:
        return None
    # a year bound as well as a month/day one: without it a quoted 8-digit epoch
    # column ("10000101") reads as a year-1000 date instead of 1970-04-26
    if (int(y.min()) < 1800 or int(y.max()) > 2200
            or int(mo.min()) < 1 or int(mo.max()) > 12
            or int(dy.min()) < 1 or int(dy.max()) > 31):
        return None
    secs = _ymd_to_days(y, mo, dy).astype("float64") * 86400.0
    if end == w:
        return secs
    lead = int(first[end])
    if lead not in (32, 84, 116) or not bool(np.all(m[:, end] == lead)):   # ' ' 'T' 't'
        return None
    tail = _day_seconds_block(m[:, end + 1:])
    return None if tail is None else secs + tail


def to_seconds(arr, mode):
    if mode == "arrow":
        import pyarrow.compute as pc
        return pc.cast(pc.cast(arr, pa.timestamp("ns")), pa.int64()
                       ).to_numpy(zero_copy_only=False).astype("float64") / 1e9
    if mode.startswith("epoch"):
        div = {"epoch_s": 1.0, "epoch_ms": 1e3, "epoch_us": 1e6, "epoch_ns": 1e9}[mode]
        return np.asarray(arr.to_numpy(zero_copy_only=False), dtype="float64") / div
    if mode in ("yyyymmdd", "yyyymmddhhmmss"):
        x = np.asarray(arr.to_numpy(zero_copy_only=False), dtype="float64")
        s = np.where(np.isfinite(x), x, 0).astype("int64").astype("U14")
        out = _parse_dt(s, "%Y%m%d" if mode == "yyyymmdd" else "%Y%m%d%H%M%S")
        out[~np.isfinite(x)] = np.nan
        return out
    fast = _epoch_seconds_ascii(arr)
    if fast is not None:
        return fast
    return _parse_dt(np.asarray(arr.to_pandas(), dtype=object))


def to_day_seconds(arr, mode):
    if mode == "arrow_time":
        import pyarrow.compute as pc
        unit = arr.type.unit
        div = {"s": 1.0, "ms": 1e3, "us": 1e6, "ns": 1e9}[unit]
        return pc.cast(arr, pa.int64()).to_numpy(zero_copy_only=False).astype("float64") / div
    if mode == "int_sec":
        return np.asarray(arr.to_numpy(zero_copy_only=False), dtype="float64")
    if mode == "int_hhmmss":
        x = np.asarray(arr.to_numpy(zero_copy_only=False), dtype="float64")
        v = np.where(np.isfinite(x), x, 0).astype("int64")
        return (v // 10000 * 3600 + v // 100 % 100 * 60 + v % 100).astype("float64")
    fast = _day_seconds_ascii(arr)
    if fast is not None:
        return fast
    pd = _pd()
    td = pd.to_timedelta(pd.Series(np.asarray(arr.to_pandas(), dtype=object)), errors="coerce")
    return td.dt.total_seconds().to_numpy(dtype="float64")


# ------------------------------------------------------------------- formats

def _ext(path):
    p = path.lower()
    for z in (".gz", ".bz2", ".zst", ".zstd", ".lz4", ".snappy", ".br"):
        if p.endswith(z):
            p = p[: -len(z)]
            break
    return os.path.splitext(p)[1]


def file_format(path):
    try:
        with pa.input_stream(path) as f:
            magic = f.read(8) or b""
    except Exception:
        magic = b""
    if magic[:4] == b"PAR1":
        return "parquet"
    if magic[:6] == b"ARROW1":
        return "feather"
    e = _ext(path)
    if e in (".parquet", ".pq", ".parq"):
        return "parquet"
    if e in (".feather", ".arrow", ".ipc"):
        return "feather"
    if e in (".json", ".jsonl", ".ndjson"):
        return "json"
    # .xlsx and .xlsm are what openpyxl reads, so those work out of the box.
    # .xls needs xlrd and .ods needs odfpy, which requirements.txt does not
    # install -- but they stay on this path, because pandas then says exactly
    # which package to install.  Sending them to the CSV reader instead only
    # turned that into a parse error about a binary file.
    if e in (".xlsx", ".xls", ".xlsm", ".ods"):
        return "excel"
    return "csv"


def _delimiter(path):
    with pa.input_stream(path) as f:
        head = f.read(1 << 16) or b""
    line = head.split(b"\n", 1)[0]
    counts = {d: line.count(d) for d in (b",", b";", b"\t", b"|")}
    d = max(counts, key=counts.get)
    return d.decode() if counts[d] else ","


def open_batches(path, columns=None, batch_size=BATCH, headerless=False, block=BLOCK,
                 numeric=()):
    """Iterator of pyarrow RecordBatch over any supported file.

    `numeric` names columns to read as float64 instead of letting the CSV
    reader guess.  It guesses from the first block only, so a column that is
    empty for the first million rows is typed null and every later value in it
    is a fatal "CSV conversion error to null" -- which is what an MT5 tick
    export does with <LAST> on a forex pair.
    """
    fmt = file_format(path)
    if fmt == "parquet":
        import pyarrow.parquet as pq
        pf = pq.ParquetFile(path)
        names = set(pf.schema_arrow.names)
        cols = [c for c in columns if c in names] if columns else None
        return pf.iter_batches(batch_size=batch_size, columns=cols)
    if fmt in ("feather", "json", "excel"):
        if fmt == "feather":
            import pyarrow.feather as feather
            # mapped, not read: a big Arrow file is then paged in as it is
            # converted instead of being held whole in memory first
            table = feather.read_table(path, memory_map=True)
        elif fmt == "json":
            import pyarrow.json as paj
            table = paj.read_json(path)
        else:
            table = pa.Table.from_pandas(_pd().read_excel(path), preserve_index=False)
        if columns:
            table = table.select([c for c in columns if c in table.column_names])
        return iter(table.to_batches(batch_size))
    import pyarrow.csv as pacsv
    ro = pacsv.ReadOptions(block_size=block, autogenerate_column_names=headerless)
    po = pacsv.ParseOptions(delimiter=_delimiter(path))
    co = pacsv.ConvertOptions(include_columns=list(columns) if columns else None,
                              column_types={c: pa.float64() for c in numeric},
                              strings_can_be_null=True)
    return pacsv.open_csv(pa.input_stream(path), read_options=ro,
                          parse_options=po, convert_options=co)


# -------------------------------------------------------------------- source

class Source:
    """Sniffs one file, then streams it as normalised numpy batches."""

    def __init__(self, path):
        self.path = path
        self.name = os.path.splitext(os.path.basename(path))[0]
        self.headerless = False
        first = next(iter(open_batches(path, None, 4096, block=SNIFF)), None)
        if first is None or first.num_rows == 0:
            raise ValueError(f"{os.path.basename(path)}: no rows")
        try:
            self.kind, ts, self.cols = map_columns(first.schema.names)
        except ValueError:
            if file_format(path) != "csv":
                raise
            self.headerless = True
            first = next(iter(open_batches(path, None, 4096, True, SNIFF)))
            n = first.num_rows and len(first.schema.names)
            roles = POSITIONAL.get(n, ("ts", "open", "high", "low", "close", "vol"))
            names = first.schema.names
            self.cols = {r: names[i] for i, r in enumerate(roles) if i < len(names) and r != "ts"}
            ts = names[0]
            self.kind = "ohlc" if "open" in self.cols else "tick"

        self.ts = ts
        if isinstance(ts, tuple):
            self.tsmode = ts_mode(first.column(first.schema.get_field_index(ts[0])))
            self.tmode = time_mode(first.column(first.schema.get_field_index(ts[1])))
            used = list(ts)
        elif ts is not None:
            self.tsmode = ts_mode(first.column(first.schema.get_field_index(ts)))
            self.tmode = None
            used = [ts]
        else:  # no clock in the file: fall back to row number as seconds
            self.tsmode = self.tmode = None
            used = []
        self.used = used + [c for c in self.cols.values() if c not in used]
        self.rows = 0

    def __repr__(self):
        return f"<Source {self.name} {self.kind} cols={sorted(self.cols)}>"

    def batches(self, batch_size=BATCH, block=BLOCK):
        self.rows = 0
        for b in open_batches(self.path, self.used, batch_size, self.headerless,
                              block=block, numeric=tuple(self.cols.values())):
            d = self._convert(b)
            if d["ts"].size:
                yield d

    def _convert(self, b):
        get = lambda name: b.column(b.schema.get_field_index(name))
        if self.ts is None:
            ts = np.arange(self.rows, self.rows + b.num_rows, dtype="float64")
        elif isinstance(self.ts, tuple):
            ts = to_seconds(get(self.ts[0]), self.tsmode) + to_day_seconds(get(self.ts[1]), self.tmode)
        else:
            ts = to_seconds(get(self.ts), self.tsmode)
        self.rows += b.num_rows
        out = {"ts": ts}
        for role, name in self.cols.items():
            out[role] = np.asarray(get(name).to_numpy(zero_copy_only=False), dtype="float64")
        keep = np.isfinite(ts)
        if not keep.all():
            out = {k: v[keep] for k, v in out.items()}
        # argsort allocates 8 bytes a row and costs O(n log n); market data
        # arrives in order, so check first -- one pass, one byte a row, and
        # nothing allocated on the path that actually runs.
        t = out["ts"]
        if t.size > 1 and not bool(np.all(t[1:] >= t[:-1])):
            order = np.argsort(t, kind="stable")
            out = {k: v[order] for k, v in out.items()}
        return out


def aggregate(starts, ts, o, h, l, c, vol, tf, end=None):
    """OHLCV bars for the runs [starts[j], starts[j+1]) of a sorted series.

    `starts` indexes the first row of each bar, `end` is one past the last row
    to use (the whole series when None).  A tick series passes its price as all
    four of o/h/l/c; aggregating coarser bars out of finer ones passes the four
    columns it has.

    This was written out three times -- engine's tick path, engine's base-bar
    path and the cache writer -- and held in step by a test that checked two of
    them against each other.  One copy now, same test.
    """
    n = ts.size if end is None else int(end)
    e = np.empty(starts.size, dtype="int64")
    e[:-1], e[-1] = starts[1:] - 1, n - 1
    return {"ts": np.floor(ts[starts] / tf) * tf, "open": o[starts],
            "high": np.fmax.reduceat(h[:n], starts),
            "low": np.fmin.reduceat(l[:n], starts),
            "close": c[e], "vol": np.add.reduceat(vol[:n], starts)}


# ---------------------------------------------------------------------- cache
# Every format above is read once into plain float64 columns on disk, then
# memory-mapped.  Replay becomes array slicing: no per-market prefetch buffer,
# no re-parsing on Restart, and the OS pages what is actually looked at.
# Note: the cache costs about as much disk as the data is wide in float64;
# key on (path, size, mtime) so an edited file rebuilds itself.

CACHE_V = 7          # 7: second-resolution base bars; 6: _parse_dt unit fix
BASE_TF = 1.0        # seconds a base bar covers; see _BaseBars
CACHE_DIR = os.environ.get("MARKET_REPLAY_CACHE") or os.path.join(
    os.environ.get("LOCALAPPDATA") or os.path.expanduser("~"), "MarketReplay", "cache")
DERIVED = ("price",)     # ffilled price: stored only for ticks, else it IS close


def cache_dir(path):
    st = os.stat(path)
    key = hashlib.blake2b(
        f"{os.path.abspath(path)}|{st.st_size}|{int(st.st_mtime)}|{CACHE_V}".encode(),
        digest_size=12).hexdigest()
    return os.path.join(CACHE_DIR, key)


def _ffill(x, seed=np.nan):
    bad = ~np.isfinite(x)
    if bad.any():
        idx = np.where(~bad, np.arange(x.size), -1)
        np.maximum.accumulate(idx, out=idx)
        lead = idx < 0
        x[~lead] = x[idx[~lead]]
        x[lead] = seed
    return x[-1] if x.size and np.isfinite(x[-1]) else seed


class _BaseBars:
    """Writes second-resolution bars while the tick columns stream past.

    Changing the timeframe on a tick file re-buckets the whole file.  That is
    fine at a few million ticks and impossible at a few billion: engine's
    searchsorted pass does nb binary searches over the ts column and then four
    reduceat passes over price, so a 1 TB file means hours of mostly random
    reads.  Aggregating from these bars instead reads a column sized by
    seconds-of-trading rather than by ticks -- on tick data arriving ten a
    second that is a tenth of the bytes, and the result is bit-identical
    because every timeframe the app offers is a whole number of seconds.

    Cost is one extra column set, about 48 bytes a base bar.

    shortcut: only one level, so a 1-month chart still reads every second of
    the file (a 1-second chart maps these columns as they are); add coarser levels
    (a minute, an hour) if either becomes the slow case.
    """

    KEYS = ("ts", "open", "high", "low", "close", "vol", "i")

    def __init__(self, tmp, tf=BASE_TF):
        self.tf = float(tf)
        self.f = {k: open(os.path.join(tmp, "base_" + k + ".f8"), "wb") for k in self.KEYS}
        self.rows = 0
        self.held = None      # the bar still open: (first tick index, ts, price, vol)

    def feed(self, i0, ts, p, v):
        """Take one batch.  i0 is the index of ts[0] in the whole file."""
        if v is None:
            v = np.zeros(ts.size)
        else:
            # Exactly what engine's tick path does, so the two agree bit for
            # bit -- including leaving an inf alone, which nan_to_num would not.
            v = np.asarray(v, dtype="float64")
            v = np.nan_to_num(v) if np.isnan(v).any() else v
        if self.held is not None:
            i0, hts, hp, hv = self.held
            ts = np.concatenate((hts, ts))
            p = np.concatenate((hp, p))
            v = np.concatenate((hv, v))
            self.held = None
        if ts.size == 0:
            return
        bucket = np.floor(ts / self.tf)
        s = np.concatenate(([0], np.flatnonzero(bucket[1:] != bucket[:-1]) + 1))
        # The last bucket in the batch may still take ticks from the next one,
        # so hold it back rather than emitting a bar that is only half there.
        cut = int(s[-1])
        self.held = (i0 + cut, ts[cut:], p[cut:], v[cut:])
        if s.size > 1:
            self._emit(i0, ts, p, v, s[:-1], cut)

    def _emit(self, i0, ts, p, v, s, end):
        out = aggregate(s, ts, p, p, p, p, v, self.tf, end)
        # float64 like every other cache column, so mapped() needs no second
        # dtype; exact to 2**53, far past any row count.
        out["i"] = (i0 + s).astype("float64")
        for k in self.KEYS:
            self.f[k].write(np.ascontiguousarray(out[k], dtype="float64").tobytes())
        self.rows += int(s.size)

    def close(self):
        if self.held is not None and self.held[1].size:
            i0, ts, p, v = self.held
            self._emit(i0, ts, p, v, np.zeros(1, dtype="int64"), ts.size)
        self.held = None
        for f in self.f.values():
            f.close()


# Report every this many rows while converting.  A 1 TB tick file is a couple
# of hours of one-pass conversion; without a sign of life the window looks hung
# for the whole of it.  Rows, not a percentage: the row count of a compressed
# or streamed CSV is not known until it has been read.
PROGRESS_EVERY = 1 << 21


def build_cache(path, out, progress=None):
    """Stream the file through Source into raw float64 columns + meta.json.

    `progress(rows)` is called from this thread every PROGRESS_EVERY rows, and
    once at the end.  It must not raise and must not block.
    """
    src = Source(path)
    # A temp directory of this builder's own.  It used to be out + ".part" for
    # everybody, and the first line of the build deletes it -- so a second app
    # window opening the same new file deleted the first one's half-written
    # columns underneath it.  Raced four times, both sides failed three of
    # them, with "index 1199999 is out of bounds for axis 0 with size 932760"
    # and a missing meta.json.  os.replace below is already atomic, so the
    # loser of a race simply writes the same answer twice.
    tmp = f"{out}.part.{os.getpid()}.{threading.get_ident()}"
    shutil.rmtree(tmp, ignore_errors=True)
    os.makedirs(tmp, exist_ok=True)
    keys = ["ts"] + sorted(src.cols) + ([] if src.kind != "tick" else list(DERIVED))
    # One price rule for the whole file, decided here rather than per batch.
    # An MT5 forex export carries a <LAST> on a handful of ticks an hour; taking
    # it whenever it appeared made the price jump off the book and sit stale
    # until the next batch -- measured on EURUSD, a median 2.65 pips off the
    # mid and up to 59.  With a book, the mid is the mark.
    use_mid = "bid" in src.cols and "ask" in src.cols
    files = {k: open(os.path.join(tmp, k + ".f8"), "wb") for k in keys}
    base = _BaseBars(tmp) if src.kind == "tick" else None
    seed = {k: np.nan for k in ("bid", "ask", "close", "price")}
    rows = said = 0
    try:
        last_ts = -np.inf
        for d in src.batches():
            ts = np.ascontiguousarray(d["ts"], dtype="float64")
            np.maximum.accumulate(ts, out=ts)          # searchsorted needs monotone ts
            if ts.size and ts[0] < last_ts:
                np.maximum(ts, last_ts, out=ts)
            if ts.size:
                last_ts = float(ts[-1])
            d = dict(d, ts=ts)
            for k in ("bid", "ask", "close"):
                if k in d:
                    seed[k] = _ffill(d[k], seed[k])
            if use_mid:
                p = (d["bid"] + d["ask"]) / 2.0
            elif d.get("close") is not None and np.isfinite(d["close"]).any():
                p = d["close"].copy()
            elif d.get("bid") is not None or d.get("ask") is not None:
                p = (d.get("bid") if d.get("bid") is not None else d["ask"]).copy()
            else:
                p = np.full(d["ts"].size, np.nan)
            seed["price"] = _ffill(p, seed["price"])
            d = dict(d, price=p)
            if base is not None:
                base.feed(rows, ts, p, d.get("vol"))
            for k in keys:
                v = d.get(k)
                files[k].write((np.full(d["ts"].size, np.nan) if v is None
                                else np.ascontiguousarray(v, dtype="float64")).tobytes())
            rows += d["ts"].size
            if progress is not None and rows - said >= PROGRESS_EVERY:
                said = rows
                progress(rows)
    finally:
        for f in files.values():
            f.close()
        if base is not None:
            base.close()
    try:
        if not rows:
            raise ValueError(f"{os.path.basename(path)}: no rows")
        with open(os.path.join(tmp, "meta.json"), "w", encoding="utf-8") as f:
            json.dump({"name": src.name, "kind": src.kind, "rows": rows, "keys": keys,
                       # which file this is a cache of, so _drop_stale can tell
                       "path": os.path.abspath(path),
                       "cols": sorted(src.cols),
                       "base_tf": BASE_TF if base is not None else 0.0,
                       "base_rows": base.rows if base is not None else 0,
                       "base_keys": list(_BaseBars.KEYS) if base is not None else []}, f)
        # First one to finish wins, and nothing deletes a cache that is already
        # in place: mapped() only gets here when there was no meta.json, so a
        # directory holding one is a finished cache somebody else just built,
        # and it says the same thing ours does.  Deleting it to make room for
        # an identical copy only opened a window for a reader to find nothing.
        if os.path.exists(os.path.join(out, "meta.json")):
            return
        os.replace(tmp, out)            # atomic, and tmp is gone afterwards
        tmp = None
    finally:
        # A unique tmp per builder is what stops two of them wiping each other,
        # but it also means nothing else will ever clear ours: tidy up after a
        # failed or beaten build rather than leaving half a cache on the disk.
        if tmp is not None:
            shutil.rmtree(tmp, ignore_errors=True)


def _drop_stale(out, path):
    """Delete earlier caches of the same file.

    A cache folder is named after a hash of the path, size and mtime, so a
    re-exported file is a new folder and the old one used to stay for ever:
    one 38.7 MB file exported three times left three full copies, 330 MB, and
    nothing on disk said which belonged to what.  meta.json now names its
    source, so the siblings can go.  A cache written before that has no
    "path" and is left alone rather than guessed at.
    """
    want = os.path.abspath(path)
    keep = os.path.basename(out)
    try:
        names = os.listdir(CACHE_DIR)
    except OSError:
        return
    for name in names:
        if name == keep:
            continue
        old = os.path.join(CACHE_DIR, name)
        try:
            with open(os.path.join(old, "meta.json"), encoding="utf-8") as f:
                if json.load(f).get("path") != want:
                    continue
        except (OSError, ValueError):
            continue          # not a finished cache, or not this file's
        shutil.rmtree(old, ignore_errors=True)


def mapped(path, progress=None):
    """-> (meta, {column: read-only memmap}).  Builds the cache on first use.

    `progress(rows)` only fires on that first build; a cache that is already
    there is mapped without reading it.
    """
    out = cache_dir(path)
    if not os.path.exists(os.path.join(out, "meta.json")):
        os.makedirs(CACHE_DIR, exist_ok=True)
        build_cache(path, out, progress)
        _drop_stale(out, path)
        if progress is not None:
            progress(None)              # None means finished
    with open(os.path.join(out, "meta.json"), encoding="utf-8") as f:
        meta = json.load(f)
    # np.asarray strips the memmap subclass without copying: np.memmap defines
    # __getitem__ in Python, which costs ~14 us a call -- more than everything
    # else in a frame once there are 500 cursors reading every tick.
    cols = {k: np.asarray(np.memmap(os.path.join(out, k + ".f8"),
                                    dtype="float64", mode="r"))
            for k in meta["keys"] + ["base_" + k for k in meta.get("base_keys", [])]}
    if "price" not in cols and "close" in cols:
        cols["price"] = cols["close"]        # bars already carry a gap-free close
    return meta, cols
