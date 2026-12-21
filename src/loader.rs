//! Any market-data file in, float64 columns on disk out.
//!
//! The first open of a file converts it once: the text is cut at line ends
//! and parsed on every core, then written in order as one raw column a file.
//! After that a file is memory-mapped, so opening it costs nothing however
//! long it is and replaying is reading an array.
//!
//! The cache is the same one the Python versions wrote -- same key, same
//! files -- so a machine that has caches already does not rebuild them.

use std::fs::{self, File};
use std::io::{self, BufWriter, Read, Write};
use std::ops::Deref;
use std::path::{Path, PathBuf};
use std::sync::Arc;

use arrow::array::{Array, ArrayRef, AsArray, RecordBatch};
use arrow::datatypes::{DataType, Float64Type, Int64Type, TimeUnit};
use memmap2::Mmap;
use rayon::prelude::*;

use crate::times::{Clock, DayClock, Num, number, trim};

pub type Res<T> = Result<T, String>;
/// Told how many rows are done while a file converts.
pub type Progress<'a> = &'a (dyn Fn(u64) + Sync);

pub const CACHE_V: u32 = 7;
pub const BASE_TF: f64 = 1.0;
const CHUNK: usize = 4 << 20;           // text parsed by one core in one go
const GROUP: usize = 1 << 18;           // the same for rows of Parquet and Arrow
/// A file with its rows out of order is sorted in memory up to this size, and
/// above it has late rows moved up to the clock instead.
const SORT_MAX: u64 = 2 << 30;

#[derive(Clone, Copy, PartialEq, Debug)]
pub enum Kind { Tick, Ohlc }

// ------------------------------------------------------------------- columns

const TS: &[&str] = &["timestamp", "datetime", "datetimeutc", "dateandtime", "time", "date", "ts", "epoch",
    "epochtime", "unixtime", "unix", "t", "gmttime", "localtime", "opentime", "bartime", "candletime",
    "tradetime", "exchangetime", "timeutc", "index"];
/// role -> the names vendors give it.  In alphabetical order of role, which
/// is the order the cache lists its columns in.
const ROLES: &[(&str, &[&str])] = &[
    ("ask", &["ask", "askprice", "bestask", "a", "ask1", "askpx", "ap", "offer", "offerprice", "bestoffer", "askopen"]),
    ("asksz", &["asksize", "askvolume", "askqty", "askvol", "asize", "asksz"]),
    ("bid", &["bid", "bidprice", "bestbid", "b", "bid1", "bidpx", "bp", "bidopen"]),
    ("bidsz", &["bidsize", "bidvolume", "bidqty", "bidvol", "bsize", "bidsz"]),
    ("close", &["close", "c", "closeprice", "last", "lastprice", "lasttradedprice", "price", "ltp", "settle",
                "adjclose", "closeadj", "tradeprice", "mid"]),
    ("high", &["high", "h", "highprice", "hi"]),
    ("low", &["low", "l", "lowprice", "lo"]),
    ("open", &["open", "o", "openprice", "op"]),
    ("vol", &["volume", "vol", "v", "tickvol", "tickvolume", "realvolume", "qty", "quantity", "size",
              "basevolume", "tradedqty", "lastsize", "turnover"]),
];

#[derive(Clone, Copy, Debug, PartialEq)]
enum When { None, One(usize), Two(usize, usize) }

#[derive(Clone, Debug)]
struct Layout { kind: Kind, when: When, cols: Vec<(&'static str, usize)> }

fn map_columns(names: &[String]) -> Res<Layout> {
    let norm: Vec<String> = names.iter()
        .map(|n| n.to_lowercase().chars().filter(char::is_ascii_alphanumeric).collect()).collect();
    let at = |a: &str| norm.iter().position(|n| n == a);
    let pick = |al: &[&str]| al.iter().find_map(|a| at(a));
    let when = match (at("date"), at("time")) {
        (Some(d), Some(t)) => When::Two(d, t),
        _ => pick(TS).map_or(When::None, When::One),
    };
    let cols: Vec<_> = ROLES.iter().filter_map(|(r, al)| Some((*r, pick(al)?))).collect();
    let has = |r| cols.iter().any(|c| c.0 == r);
    let kind = if has("open") && has("high") && has("low") && has("close") { Kind::Ohlc }
        else if has("close") || (has("bid") && has("ask")) { Kind::Tick }
        else { return Err(format!("no price columns recognised in: {}", names.join(", "))) };
    Ok(Layout { kind, when, cols })
}

/// A CSV with no header: go by column order.
fn positional(first: &[&[u8]]) -> Layout {
    let two = first.len() > 2 && !first[0].contains(&b':')
        && first[1].contains(&b':') && DayClock::Text.read(first[1]).is_finite();
    let (when, off) = if two { (When::Two(0, 1), 2) } else { (When::One(0), 1) };
    let roles: &[&'static str] = match first.len() - off {
        0 | 1 => &["close"],
        2 => &["close", "vol"],
        3 => &["bid", "ask", "vol"],
        4 => &["open", "high", "low", "close"],
        _ => &["open", "high", "low", "close", "vol"],
    };
    let mut cols: Vec<_> = roles.iter().enumerate().map(|(i, r)| (*r, i + off)).collect();
    cols.retain(|c| c.1 < first.len());
    cols.sort();
    Layout { kind: if roles[0] == "open" { Kind::Ohlc } else { Kind::Tick }, when, cols }
}

/// Some rows of a file as numbers: the time, then each column of the layout.
#[derive(Default)]
struct Batch { ts: Vec<f64>, cols: Vec<Vec<f64>> }

impl Batch {
    fn sorted(mut self) -> Batch {
        if self.ts.windows(2).any(|w| w[1] < w[0]) {
            let mut order: Vec<u32> = (0..self.ts.len() as u32).collect();
            order.par_sort_by(|&a, &b| self.ts[a as usize].total_cmp(&self.ts[b as usize]));
            let take = |v: &Vec<f64>| order.iter().map(|&i| v[i as usize]).collect();
            self.cols = self.cols.par_iter().map(take).collect();
            self.ts = take(&self.ts);
        }
        self
    }
}

// ----------------------------------------------------------------------- text

/// One line's fields.  Quotes are honoured, so a comma inside them is not a
/// separator; `number` and `trim` take the quotes off.
struct Fields<'a> { line: &'a [u8], delim: u8, done: bool }

impl<'a> Iterator for Fields<'a> {
    type Item = &'a [u8];
    #[inline]
    fn next(&mut self) -> Option<&'a [u8]> {
        if self.done { return None }
        let from = if self.line.first() == Some(&b'"') {
            self.line[1..].iter().position(|&c| c == b'"').map_or(0, |k| k + 1)
        } else { 0 };
        match self.line[from..].iter().position(|&c| c == self.delim) {
            Some(k) => {
                let (f, rest) = self.line.split_at(from + k);
                self.line = &rest[1..];
                Some(f)
            }
            None => { self.done = true; Some(self.line) }
        }
    }
}

fn fields(line: &[u8], delim: u8) -> Fields<'_> { Fields { line, delim, done: false } }

fn lines(text: &[u8]) -> impl Iterator<Item = &[u8]> {
    text.split(|&c| c == b'\n').map(|l| l.strip_suffix(b"\r").unwrap_or(l)).filter(|l| !l.is_empty())
}

struct Csv { delim: u8, skip: usize, layout: Layout, clock: Clock, day: DayClock }

impl Csv {
    /// `head` is the start of the file; `probes` are whole lines from further
    /// in, which settle what the first page leaves open (is 03/04 March?).
    fn sniff(head: &[u8], probes: &[&[u8]]) -> Res<Csv> {
        let first = lines(head).next().ok_or("no rows")?;
        let delim = *b",;\t|".iter().rev().max_by_key(|&&d| first.iter().filter(|&&c| c == d).count()).unwrap();
        let cells: Vec<&[u8]> = fields(first, delim).map(trim).collect();
        let names: Vec<String> = cells.iter().map(|c| String::from_utf8_lossy(c).into_owned()).collect();
        let bom = if head.starts_with(b"\xef\xbb\xbf") { 3 } else { 0 };
        let (mut layout, skip) = match map_columns(&names) {
            Ok(l) => (l, head.iter().position(|&c| c == b'\n').map_or(head.len(), |k| k + 1)),
            Err(_) if cells.len() > 1 && cells[0].iter().any(u8::is_ascii_digit) => (positional(&cells), bom),
            Err(e) => return Err(e),
        };
        let rows: Vec<Vec<&[u8]>> = lines(&head[skip..]).take(2000)
            .chain(probes.iter().flat_map(|p| lines(p).take(200)))
            .map(|l| fields(l, delim).collect()).collect();
        let col = |i: usize| rows.iter().filter_map(|r| r.get(i).copied()).collect::<Vec<_>>();
        if layout.when == When::None && !layout.cols.iter().any(|c| c.1 == 0) {
            // a first column with no name anyone would call a clock, holding one
            if let Some(Clock::Text(_)) = Clock::sniff(&col(0)) { layout.when = When::One(0) }
        }
        let (clock, day) = match layout.when {
            When::None => (Clock::Number(Num::Seconds), DayClock::Text),
            When::One(c) | When::Two(c, _) => (
                Clock::sniff(&col(c)).ok_or_else(|| format!("cannot read the times in column '{}'",
                    names.get(c).map_or("", |s| s)))?,
                if let When::Two(_, t) = layout.when { DayClock::sniff(&col(t)) } else { DayClock::Text }),
        };
        Ok(Csv { delim, skip, layout, clock, day })
    }

    fn parse(&self, text: &[u8]) -> Batch {
        #[derive(Clone, Copy)]
        enum Slot { Skip, Clock, Day, Col }
        let l = &self.layout;
        let (a, b) = match l.when { When::None => (None, None), When::One(a) => (Some(a), None), When::Two(a, b) => (Some(a), Some(b)) };
        let width = 1 + l.cols.iter().map(|c| c.1).chain(a).chain(b).max().unwrap_or(0);
        let mut slots = vec![Slot::Skip; width];
        // a column can fill two roles, so roles read from a row of numbers
        for c in &l.cols { slots[c.1] = Slot::Col }
        if let Some(a) = a { slots[a] = Slot::Clock }
        if let Some(b) = b { slots[b] = Slot::Day }
        let guess = text.len() / 32;
        let mut out = Batch { ts: Vec::with_capacity(guess), cols: l.cols.iter().map(|_| Vec::with_capacity(guess)).collect() };
        let mut row = vec![f64::NAN; width];
        for line in lines(text) {
            row.fill(f64::NAN);
            let (mut t, mut day) = (f64::NAN, 0.0);
            for (i, f) in fields(line, self.delim).take(width).enumerate() {
                match slots[i] {
                    Slot::Skip => {}
                    Slot::Clock => t = self.clock.read(f),
                    Slot::Day => day = self.day.read(f),
                    Slot::Col => row[i] = number(f),
                }
            }
            if a.is_none() { t = 0.0 }           // numbered by the writer
            t += day;
            if !t.is_finite() { continue }
            out.ts.push(t);
            for (v, c) in out.cols.iter_mut().zip(&l.cols) { v.push(row[c.1]) }
        }
        out.sorted()
    }
}

fn unzip(path: &Path) -> Res<Option<Box<dyn Read + Send>>> {
    let ext = path.extension().map(|e| e.to_string_lossy().to_lowercase()).unwrap_or_default();
    let f = || File::open(path).map_err(|e| e.to_string());
    Ok(Some(match &ext[..] {
        "gz" => Box::new(flate2::read::MultiGzDecoder::new(f()?)),
        "bz2" => Box::new(bzip2::read::MultiBzDecoder::new(f()?)),
        "zst" | "zstd" => Box::new(zstd::stream::read::Decoder::new(f()?).map_err(|e| e.to_string())?),
        "lz4" => Box::new(lz4_flex::frame::FrameDecoder::new(f()?)),
        "br" => Box::new(brotli::Decompressor::new(f()?, 1 << 16)),
        _ => return Ok(None),
    }))
}

/// Cut text into pieces of about CHUNK that end at a line end.
fn cut(text: &[u8], size: usize) -> Vec<&[u8]> {
    let (mut out, mut at) = (vec![], 0);
    while at < text.len() {
        let want = (at + size).min(text.len());
        let end = text[want..].iter().position(|&c| c == b'\n').map_or(text.len(), |k| want + k + 1);
        out.push(&text[at..end]);
        at = end;
    }
    out
}

fn quoted(s: &str) -> String {
    if s.contains([',', '"', '\n']) { format!("\"{}\"", s.replace(['"', '\n'], "")) } else { s.to_owned() }
}

/// Spreadsheets become CSV text and take the one path from there.
fn excel(path: &Path) -> Res<Vec<u8>> {
    use calamine::{Data, DataType as _, Reader};
    let mut book = calamine::open_workbook_auto(path).map_err(|e| e.to_string())?;
    let sheet = book.worksheet_range_at(0).ok_or("the workbook has no sheet")?.map_err(|e| e.to_string())?;
    let mut out = String::new();
    for row in sheet.rows() {
        let cells: Vec<String> = row.iter().map(|c| match c {
            Data::DateTime(d) if d.as_f64() < 1.0 => c.as_time().map(|t| t.to_string()).unwrap_or_default(),
            Data::DateTime(_) => c.as_datetime().map(|t| t.format("%Y-%m-%d %H:%M:%S%.3f").to_string()).unwrap_or_default(),
            Data::Empty | Data::Error(_) => String::new(),
            _ => quoted(&c.to_string()),
        }).collect();
        out += &cells.join(",");
        out.push('\n');
    }
    Ok(out.into_bytes())
}

/// JSON lines, or one array of objects.
fn json(mut text: &[u8]) -> Res<Vec<u8>> {
    use serde_json::{Map, Value};
    text = text.strip_prefix(b"\xef\xbb\xbf").unwrap_or(text);
    let whole = text.iter().find(|c| !c.is_ascii_whitespace()) == Some(&b'[');
    let rows: Vec<Map<String, Value>> = if whole { serde_json::from_slice(text) }
        else { serde_json::Deserializer::from_slice(text).into_iter().collect() }.map_err(|e| e.to_string())?;
    let names: Vec<String> = rows.first().ok_or("no rows")?.keys().cloned().collect();
    let mut out = names.iter().map(|n| quoted(n)).collect::<Vec<_>>().join(",") + "\n";
    for r in &rows {
        let cells: Vec<String> = names.iter().map(|n| match r.get(n) {
            None | Some(Value::Null) => String::new(),
            Some(Value::String(s)) => quoted(s),
            Some(v) => quoted(&v.to_string()),
        }).collect();
        out += &cells.join(",");
        out.push('\n');
    }
    Ok(out.into_bytes())
}

// ---------------------------------------------------------- Parquet and Arrow

fn floats(a: &ArrayRef) -> Res<Vec<f64>> {
    let a = arrow::compute::cast(a, &DataType::Float64).map_err(|e| e.to_string())?;
    let a = a.as_primitive::<Float64Type>();
    Ok(if a.null_count() == 0 { a.values().to_vec() } else { a.iter().map(|x| x.unwrap_or(f64::NAN)).collect() })
}

fn texts(a: &ArrayRef) -> Res<Vec<Option<String>>> {
    let a = arrow::compute::cast(a, &DataType::Utf8).map_err(|e| e.to_string())?;
    Ok(a.as_string::<i32>().iter().map(|s| s.map(str::to_owned)).collect())
}

fn is_text(t: &DataType) -> bool {
    matches!(t, DataType::Utf8 | DataType::LargeUtf8 | DataType::Utf8View | DataType::Dictionary(..))
}

fn per_second(u: &TimeUnit) -> f64 {
    match u { TimeUnit::Second => 1.0, TimeUnit::Millisecond => 1e3, TimeUnit::Microsecond => 1e6, TimeUnit::Nanosecond => 1e9 }
}

/// A date and time held as numbers of some unit.
fn scaled(a: &ArrayRef, per: f64) -> Res<Vec<f64>> {
    let a = arrow::compute::cast(a, &DataType::Int64).map_err(|e| e.to_string())?;
    Ok(a.as_primitive::<Int64Type>().iter().map(|x| x.map_or(f64::NAN, |x| x as f64 / per)).collect())
}

#[derive(Clone, Copy)]
struct ArrowClock { clock: Clock, day: DayClock }

fn arrow_clock(a: &ArrayRef, k: &ArrowClock) -> Res<Vec<f64>> {
    Ok(match a.data_type() {
        DataType::Timestamp(u, _) => scaled(a, per_second(u))?,
        DataType::Date32 => scaled(&arrow::compute::cast(a, &DataType::Int32).map_err(|e| e.to_string())?, 1.0)?
            .into_iter().map(|d| d * 86400.0).collect(),
        DataType::Date64 => scaled(a, 1e3)?,
        t if is_text(t) => texts(a)?.iter().map(|s| s.as_ref().map_or(f64::NAN, |s| k.clock.read(s.as_bytes()))).collect(),
        _ => { let Clock::Number(n) = k.clock else { return Err("cannot read the time column".into()) };
               floats(a)?.into_iter().map(|x| n.seconds(x)).collect() }
    })
}

fn arrow_day(a: &ArrayRef, k: &ArrowClock) -> Res<Vec<f64>> {
    Ok(match a.data_type() {
        DataType::Time32(u) => scaled(&arrow::compute::cast(a, &DataType::Int32).map_err(|e| e.to_string())?, per_second(u))?,
        DataType::Time64(u) => scaled(a, per_second(u))?,
        t if is_text(t) => texts(a)?.iter().map(|s| s.as_ref().map_or(f64::NAN, |s| k.day.read(s.as_bytes()))).collect(),
        _ => floats(a)?.into_iter().map(|x| k.day.read(format!("{x}").as_bytes())).collect(),
    })
}

fn sniff_arrow(b: &RecordBatch, l: &Layout) -> Res<ArrowClock> {
    let sample = |i: usize| -> Res<Vec<String>> {
        let a = b.column(i).slice(0, b.num_rows().min(4096));
        if is_text(a.data_type()) { Ok(texts(&a)?.into_iter().flatten().collect()) }
        else if a.data_type().is_numeric() { Ok(floats(&a)?.into_iter().filter(|x| x.is_finite()).map(|x| x.to_string()).collect()) }
        else { Ok(vec![]) }
    };
    let bytes = |v: &[String]| v.iter().map(|s| s.clone().into_bytes()).collect::<Vec<_>>();
    let (c, d) = match l.when { When::None => (vec![], vec![]), When::One(c) => (sample(c)?, vec![]), When::Two(c, d) => (sample(c)?, sample(d)?) };
    let (c, d) = (bytes(&c), bytes(&d));
    Ok(ArrowClock {
        clock: Clock::sniff(&c.iter().map(|s| &s[..]).collect::<Vec<_>>()).unwrap_or(Clock::Number(Num::Seconds)),
        day: DayClock::sniff(&d.iter().map(|s| &s[..]).collect::<Vec<_>>()),
    })
}

/// `l` holds column numbers of the whole file; a projected batch is looked up
/// by name instead.
fn from_arrow(b: &RecordBatch, l: &Layout, names: &[String], k: &ArrowClock) -> Res<Batch> {
    let col = |i: usize| b.column_by_name(&names[i]).ok_or_else(|| format!("column '{}' went missing", names[i]));
    let mut ts = match l.when {
        When::None => vec![0.0; b.num_rows()],
        When::One(c) => arrow_clock(col(c)?, k)?,
        When::Two(c, d) => arrow_clock(col(c)?, k)?.into_iter().zip(arrow_day(col(d)?, k)?).map(|(a, b)| a + b).collect(),
    };
    let mut cols = vec![];
    for (_, i) in &l.cols {
        let a = col(*i)?;
        cols.push(if is_text(a.data_type()) {
            texts(a)?.iter().map(|s| s.as_ref().map_or(f64::NAN, |s| number(s.as_bytes()))).collect()
        } else { floats(a)? });
    }
    if ts.iter().any(|t| !t.is_finite()) {
        let keep: Vec<bool> = ts.iter().map(|t| t.is_finite()).collect();
        for c in cols.iter_mut().chain([&mut ts]) {
            let mut k = keep.iter();
            c.retain(|_| *k.next().unwrap());
        }
    }
    Ok(Batch { ts, cols }.sorted())
}

// ---------------------------------------------------------------------- cache

/// A column: mapped from the cache, or built in memory.  Clones share it.
#[derive(Clone)]
pub enum Col { Map(Arc<Mmap>), Mem(Arc<Vec<f64>>) }

impl Deref for Col {
    type Target = [f64];
    fn deref(&self) -> &[f64] {
        match self {
            // SAFETY: a map starts on a page, so it is aligned for f64, every
            // bit pattern is an f64, and the length is rounded down.
            Col::Map(m) => unsafe { std::slice::from_raw_parts(m.as_ptr().cast(), m.len() / 8) },
            Col::Mem(v) => v,
        }
    }
}

impl From<Vec<f64>> for Col { fn from(v: Vec<f64>) -> Col { Col::Mem(Arc::new(v)) } }

pub fn cache_root() -> PathBuf {
    if let Some(p) = std::env::var_os("MARKET_REPLAY_CACHE").filter(|p| !p.is_empty()) { return p.into() }
    std::env::var_os("LOCALAPPDATA").filter(|p| !p.is_empty()).map(PathBuf::from)
        .or_else(std::env::home_dir).unwrap_or_default().join("MarketReplay").join("cache")
}

/// The path spelt the way Python's os.path.abspath spells it, because that
/// spelling is part of the cache key.
pub fn abspath(path: &Path) -> PathBuf {
    let p = std::path::absolute(path).unwrap_or_else(|_| path.to_owned());
    if cfg!(windows) { return p }
    let mut out = PathBuf::new();
    for c in p.components() {
        if c == std::path::Component::ParentDir { out.pop(); } else { out.push(c) }
    }
    out
}

pub fn cache_dir(path: &Path) -> Res<PathBuf> {
    use blake2::digest::{Update, VariableOutput};
    let st = fs::metadata(path).map_err(|e| e.to_string())?;
    let mtime = st.modified().ok().and_then(|t| t.duration_since(std::time::UNIX_EPOCH).ok()).map_or(0, |d| d.as_secs());
    let key = format!("{}|{}|{mtime}|{CACHE_V}", abspath(path).display(), st.len());
    let mut h = blake2::Blake2bVar::new(12).unwrap();
    h.update(key.as_bytes());
    let mut out = [0u8; 12];
    h.finalize_variable(&mut out).unwrap();
    Ok(cache_root().join(out.iter().map(|b| format!("{b:02x}")).collect::<String>()))
}

pub struct Mapped { pub name: String, pub kind: Kind, pub rows: usize, pub base_rows: usize, cols: Vec<(String, Col)> }

impl Mapped {
    pub fn get(&self, key: &str) -> Option<Col> { self.cols.iter().find(|c| c.0 == key).map(|c| c.1.clone()) }
}

struct Cols { names: Vec<String>, files: Vec<BufWriter<File>> }

fn put(f: &mut impl Write, v: &[f64]) -> io::Result<()> {
    // SAFETY: f64 has no padding, and the cache is little-endian like every
    // machine this runs on.
    f.write_all(unsafe { std::slice::from_raw_parts(v.as_ptr().cast(), size_of_val(v)) })
}

impl Cols {
    fn create(dir: &Path, names: Vec<String>) -> io::Result<Cols> {
        let files = names.iter().map(|n| Ok(BufWriter::with_capacity(1 << 20, File::create(dir.join(format!("{n}.f8")))?)))
            .collect::<io::Result<_>>()?;
        Ok(Cols { names, files })
    }
    fn close(&mut self) -> io::Result<()> { self.files.iter_mut().try_for_each(|f| f.flush()) }
}

fn fill(v: &mut [f64], seed: &mut f64) {
    for x in v { if x.is_finite() { *seed = *x } else { *x = *seed } }
}

/// Second-long bars, written beside the ticks as they stream past.  Every
/// chart timeframe is added up from these, so changing it reads a column
/// sized by seconds of trading and not by ticks.
struct Base { out: Cols, rows: usize, bar: Option<[f64; 7]> }

const BASE_KEYS: [&str; 7] = ["ts", "open", "high", "low", "close", "vol", "i"];

impl Base {
    fn feed(&mut self, row0: u64, ts: &[f64], p: &[f64], v: Option<&[f64]>) -> io::Result<()> {
        let mut done: [Vec<f64>; 7] = Default::default();
        for i in 0..ts.len() {
            let t = (ts[i] / BASE_TF).floor() * BASE_TF;
            let vol = v.map_or(0.0, |v| if v[i].is_nan() { 0.0 } else { v[i] });
            match &mut self.bar {
                Some(b) if b[0] == t => {
                    b[2] = b[2].max(p[i]);
                    b[3] = b[3].min(p[i]);
                    b[4] = p[i];
                    b[5] += vol;
                }
                bar => {
                    if let Some(b) = bar { for (d, x) in done.iter_mut().zip(b) { d.push(*x) } }
                    *bar = Some([t, p[i], p[i], p[i], p[i], vol, (row0 + i as u64) as f64]);
                }
            }
        }
        self.rows += done[0].len();
        self.out.files.iter_mut().zip(&done).try_for_each(|(f, d)| put(f, d))
    }
    fn close(&mut self) -> io::Result<()> {
        if let Some(b) = self.bar.take() {
            self.rows += 1;
            for (f, x) in self.out.files.iter_mut().zip(b) { put(f, &[x])? }
        }
        self.out.close()
    }
}

/// What feeding a batch can end in.
enum Stop { Disorder, Fail(String) }
impl From<io::Error> for Stop { fn from(e: io::Error) -> Stop { Stop::Fail(e.to_string()) } }
impl From<String> for Stop { fn from(e: String) -> Stop { Stop::Fail(e) } }

struct Writer<'a> {
    layout: Layout, cols: Cols, base: Option<Base>,
    rows: u64, last: f64, seed: Vec<f64>, price: f64, clamp: bool, progress: Progress<'a>,
}

impl Writer<'_> {
    fn feed(&mut self, mut b: Batch) -> Result<(), Stop> {
        if b.ts.is_empty() { return Ok(()) }
        if self.layout.when == When::None {
            for (i, t) in b.ts.iter_mut().enumerate() { *t = (self.rows + i as u64) as f64 }
        }
        if b.ts[0] < self.last {
            if !self.clamp { return Err(Stop::Disorder) }
            for t in &mut b.ts { if *t < self.last { *t = self.last } else { break } }
        }
        self.last = *b.ts.last().unwrap();
        for (k, (role, _)) in self.layout.cols.iter().enumerate() {
            if matches!(*role, "bid" | "ask" | "close") { fill(&mut b.cols[k], &mut self.seed[k]) }
        }
        let mut price = vec![];
        if let Some(base) = &mut self.base {
            // One rule for the whole file.  With a book the mark is the mid:
            // an MT5 forex export carries a <LAST> on a few ticks an hour, and
            // following it whenever it appeared put the price pips off.
            let col = |r| self.layout.cols.iter().position(|c| c.0 == r).map(|k| &b.cols[k]);
            price = match (col("bid"), col("ask"), col("close")) {
                (Some(bid), Some(ask), _) => bid.iter().zip(ask).map(|(b, a)| (b + a) / 2.0).collect(),
                (_, _, Some(c)) => c.clone(),
                (Some(x), ..) | (_, Some(x), _) => x.clone(),
                _ => unreachable!("a tick file has a price"),
            };
            fill(&mut price, &mut self.price);
            base.feed(self.rows, &b.ts, &price, col("vol").map(|v| &v[..]))?;
        }
        let all = std::iter::once(&b.ts).chain(&b.cols).chain((!price.is_empty()).then_some(&price));
        for (f, v) in self.cols.files.iter_mut().zip(all) { put(f, v)? }
        self.rows += b.ts.len() as u64;
        (self.progress)(self.rows);
        Ok(())
    }
}

enum Source { Text(Csv, Text), Parquet(PathBuf, Layout, Vec<String>, ArrowClock), Arrow(PathBuf, Layout, Vec<String>, ArrowClock) }
enum Text { Map(Mmap), Mem(Vec<u8>), Zip(PathBuf) }

fn map(path: &Path) -> Res<Mmap> {
    let f = File::open(path).map_err(|e| e.to_string())?;
    // SAFETY: the file is only read; if somebody truncates it meanwhile the
    // process faults, which is the usual bargain with a memory map.
    unsafe { Mmap::map(&f) }.map_err(|e| e.to_string())
}

fn arrow_names(s: &arrow::datatypes::Schema) -> Vec<String> { s.fields().iter().map(|f| f.name().clone()).collect() }

type ParquetBuilder = parquet::arrow::arrow_reader::ParquetRecordBatchReaderBuilder<File>;

impl Source {
    fn open(path: &Path) -> Res<Source> {
        let mut magic = [0u8; 6];
        let _ = File::open(path).map_err(|e| e.to_string())?.read(&mut magic).map_err(|e| e.to_string())?;
        let name = path.to_string_lossy().to_lowercase();
        let ext = |l: &[&str]| l.iter().any(|e| name.ends_with(e) || name.contains(&format!("{e}.")));
        if magic.starts_with(b"PAR1") {
            let f = File::open(path).map_err(|e| e.to_string())?;
            let b = ParquetBuilder::try_new(f).map_err(|e| e.to_string())?;
            let names = arrow_names(b.schema());
            let l = map_columns(&names)?;
            let first = b.with_batch_size(4096).build().map_err(|e| e.to_string())?.next().ok_or("no rows")?.map_err(|e| e.to_string())?;
            let k = sniff_arrow(&first, &l)?;
            return Ok(Source::Parquet(path.into(), l, names, k));
        }
        if magic.starts_with(b"ARROW1") {
            let mut r = arrow::ipc::reader::FileReader::try_new(File::open(path).map_err(|e| e.to_string())?, None).map_err(|e| e.to_string())?;
            let names = arrow_names(&r.schema());
            let l = map_columns(&names)?;
            let first = r.next().ok_or("no rows")?.map_err(|e| e.to_string())?;
            let k = sniff_arrow(&first, &l)?;
            return Ok(Source::Arrow(path.into(), l, names, k));
        }
        if ext(&[".parquet", ".pq", ".parq"]) { return Err("this is not a Parquet file".into()) }
        if ext(&[".xlsx", ".xls", ".xlsm", ".ods"]) {
            let t = excel(path)?;
            return Ok(Source::Text(Csv::sniff(&t, &[])?, Text::Mem(t)));
        }
        if let Some(mut z) = unzip(path)? {
            if ext(&[".json", ".jsonl", ".ndjson"]) {
                let mut raw = vec![];
                z.read_to_end(&mut raw).map_err(|e| e.to_string())?;
                let t = json(&raw)?;
                return Ok(Source::Text(Csv::sniff(&t, &[])?, Text::Mem(t)));
            }
            let mut head = vec![];
            z.take(1 << 20).read_to_end(&mut head).map_err(|e| e.to_string())?;
            let whole = if head.len() == 1 << 20 { head.iter().rposition(|&c| c == b'\n').map_or(head.len(), |k| k + 1) } else { head.len() };
            return Ok(Source::Text(Csv::sniff(&head[..whole], &[])?, Text::Zip(path.into())));
        }
        if fs::metadata(path).map_err(|e| e.to_string())?.len() == 0 { return Err("no rows".into()) }
        let m = map(path)?;
        if ext(&[".json", ".jsonl", ".ndjson"]) {
            let t = json(&m)?;
            return Ok(Source::Text(Csv::sniff(&t, &[])?, Text::Mem(t)));
        }
        if let [0xff, 0xfe, body @ ..] = &m[..] {                  // UTF-16, from some terminals
            let wide: Vec<u16> = body.chunks_exact(2).map(|c| u16::from_le_bytes([c[0], c[1]])).collect();
            let t = String::from_utf16_lossy(&wide).into_bytes();
            return Ok(Source::Text(Csv::sniff(&t, &[])?, Text::Mem(t)));
        }
        let head = cut(&m, 1 << 18)[0];
        // Lines from all through the file.  Cut at a line end on both sides.
        let step = m.len() / 16;
        let probes: Vec<&[u8]> = (1..16).filter(|_| m.len() > 1 << 20).filter_map(|k| {
            let s = &m[k * step..(k * step + 4096).min(m.len())];
            let (a, b) = (s.iter().position(|&c| c == b'\n')?, s.iter().rposition(|&c| c == b'\n')?);
            s.get(a + 1..b)
        }).collect();
        let csv = Csv::sniff(head, &probes)?;
        Ok(Source::Text(csv, Text::Map(m)))
    }

    fn layout(&self) -> &Layout {
        match self { Source::Text(c, _) => &c.layout, Source::Parquet(_, l, ..) | Source::Arrow(_, l, ..) => l }
    }

    /// Hand every batch to `take`, in file order.  A round of work is parsed
    /// on all cores while the round before it is written, so neither waits.
    fn each(&self, take: &mut (dyn FnMut(Batch) -> Result<(), Stop> + Send)) -> Result<(), Stop> {
        let width = rayon::current_num_threads().max(2);
        match self {
            Source::Text(csv, Text::Zip(p)) => {
                let mut z = unzip(p)?.expect("opened once already");
                let (mut carry, mut first) = (vec![], true);
                loop {
                    let mut raw = std::mem::take(&mut carry);
                    let had = raw.len();
                    (&mut z).take((CHUNK * width) as u64).read_to_end(&mut raw)?;
                    let end = raw.len() == had;
                    if !end {
                        let k = raw.iter().rposition(|&c| c == b'\n').map_or(0, |k| k + 1);
                        carry = raw.split_off(k);
                    }
                    let text = if first && !raw.is_empty() { first = false; &raw[csv.skip..] } else { &raw[..] };
                    let done: Vec<Batch> = cut(text, CHUNK).par_iter().map(|t| csv.parse(t)).collect();
                    done.into_iter().try_for_each(&mut *take)?;
                    if end { return Ok(()) }
                }
            }
            Source::Text(csv, t) => {
                let text = match t { Text::Map(m) => &m[..], Text::Mem(v) => v, Text::Zip(_) => unreachable!() };
                let pieces = cut(&text[csv.skip..], CHUNK);
                Self::rounds(pieces.chunks(width).map(|r| move || Ok(r.par_iter().map(|t| csv.parse(t)).collect())), take)
            }
            Source::Parquet(p, l, names, k) => {
                let open = || ParquetBuilder::try_new(File::open(p).map_err(|e| e.to_string())?).map_err(|e| e.to_string());
                let meta = open()?.metadata().clone();
                let groups: Vec<usize> = (0..meta.num_row_groups()).collect();
                let big = groups.iter().any(|&g| meta.row_group(g).num_rows() > 8 * GROUP as i64);
                let used: Vec<usize> = match l.when { When::None => vec![], When::One(a) => vec![a], When::Two(a, b) => vec![a, b] }
                    .into_iter().chain(l.cols.iter().map(|c| c.1)).collect();
                let read = |g: usize| -> Res<_> {
                    let b = open()?;
                    let mask = parquet::arrow::ProjectionMask::roots(b.parquet_schema(), used.iter().copied());
                    b.with_projection(mask).with_row_groups(vec![g]).with_batch_size(GROUP).build().map_err(|e| e.to_string())
                };
                let one = |b: Result<RecordBatch, arrow::error::ArrowError>| from_arrow(&b.map_err(|e| e.to_string())?, l, names, k);
                if big {                // too much of it at once for memory: stream
                    for g in groups { for b in read(g)? { take(one(b)?)? } }
                    return Ok(());
                }
                Self::rounds(groups.chunks(width).map(|r| || Ok(r.par_iter()
                    .map(|&g| read(g)?.map(&one).collect::<Res<Vec<_>>>()).collect::<Res<Vec<_>>>()?.into_iter().flatten().collect())), take)
            }
            Source::Arrow(p, l, names, k) => {
                let f = File::open(p)?;
                let r = arrow::ipc::reader::FileReader::try_new(io::BufReader::new(f), None).map_err(|e| e.to_string())?;
                for b in r { take(from_arrow(&b.map_err(|e| e.to_string())?, l, names, k)?)? }
                Ok(())
            }
        }
    }

    fn rounds<F: FnOnce() -> Res<Vec<Batch>> + Send>(
        work: impl Iterator<Item = F>, take: &mut (dyn FnMut(Batch) -> Result<(), Stop> + Send),
    ) -> Result<(), Stop> {
        let mut ready: Vec<Batch> = vec![];
        for w in work {
            let (wrote, next) = rayon::join(|| std::mem::take(&mut ready).into_iter().try_for_each(&mut *take), w);
            wrote?;
            ready = next?;
        }
        ready.into_iter().try_for_each(take)
    }
}

fn build(path: &Path, out: &Path, progress: Progress) -> Res<()> {
    let src = Source::open(path)?;
    let layout = src.layout().clone();
    let tick = layout.kind == Kind::Tick;
    // A folder of this build's own: two windows opening the same new file must
    // not delete each other's half-written columns.
    let tmp = PathBuf::from(format!("{}.part.{}.{:?}", out.display(), std::process::id(), std::thread::current().id())
        .replace(['(', ')'], ""));
    struct Tidy<'a>(&'a Path);
    impl Drop for Tidy<'_> { fn drop(&mut self) { let _ = fs::remove_dir_all(self.0); } }
    let _tidy = Tidy(&tmp);
    let small = fs::metadata(path).map_err(|e| e.to_string())?.len() <= SORT_MAX;
    let mut sort = false;
    loop {
        let _ = fs::remove_dir_all(&tmp);
        fs::create_dir_all(&tmp).map_err(|e| e.to_string())?;
        let mut keys: Vec<String> = std::iter::once("ts").chain(layout.cols.iter().map(|c| c.0)).map(str::to_owned).collect();
        if tick { keys.push("price".into()) }
        let base = if tick {
            Some(Base { out: Cols::create(&tmp, BASE_KEYS.iter().map(|k| format!("base_{k}")).collect()).map_err(|e| e.to_string())?, rows: 0, bar: None })
        } else { None };
        let mut w = Writer {
            cols: Cols::create(&tmp, keys).map_err(|e| e.to_string())?, base, rows: 0, last: f64::NEG_INFINITY,
            seed: vec![f64::NAN; layout.cols.len()], price: f64::NAN, clamp: !small, progress, layout: layout.clone(),
        };
        let fed = if sort {
            let mut all = Batch { ts: vec![], cols: vec![vec![]; layout.cols.len()] };
            src.each(&mut |b| {
                all.ts.extend(b.ts);
                for (a, c) in all.cols.iter_mut().zip(b.cols) { a.extend(c) }
                Ok(())
            }).and_then(|_| w.feed(all.sorted()))
        } else { src.each(&mut |b| w.feed(b)) };
        match fed {
            Err(Stop::Disorder) if !sort => { sort = true; continue }
            Err(Stop::Disorder) => return Err("the rows cannot be put in time order".into()),
            Err(Stop::Fail(e)) => return Err(e),
            Ok(()) => {}
        }
        if w.rows == 0 { return Err("no rows".into()) }
        w.cols.close().map_err(|e| e.to_string())?;
        if let Some(b) = &mut w.base { b.close().map_err(|e| e.to_string())? }
        let meta = serde_json::json!({
            "name": stem(path), "kind": if tick { "tick" } else { "ohlc" }, "rows": w.rows, "keys": w.cols.names,
            "path": abspath(path).to_string_lossy(), "cols": layout.cols.iter().map(|c| c.0).collect::<Vec<_>>(),
            "base_tf": if tick { BASE_TF } else { 0.0 }, "base_rows": w.base.as_ref().map_or(0, |b| b.rows),
            "base_keys": if tick { &BASE_KEYS[..] } else { &[] },
        });
        drop(w);                        // Windows will not rename a folder with open files
        fs::write(tmp.join("meta.json"), meta.to_string()).map_err(|e| e.to_string())?;
        if !out.join("meta.json").exists() && let Err(e) = fs::rename(&tmp, out) && !out.join("meta.json").exists() {
            return Err(e.to_string());
        }
        return Ok(());
    }
}

fn stem(path: &Path) -> String { path.file_stem().unwrap_or_default().to_string_lossy().into_owned() }

fn read_meta(dir: &Path) -> Option<serde_json::Value> {
    serde_json::from_slice(&fs::read(dir.join("meta.json")).ok()?).ok()
}

/// Delete earlier caches of the same file: an edited file has a new key, and
/// nothing else would ever clear the old one.
fn drop_stale(out: &Path, path: &Path) {
    let want = abspath(path).to_string_lossy().into_owned();
    for e in fs::read_dir(cache_root()).into_iter().flatten().flatten() {
        let p = e.path();
        if p != out && read_meta(&p).is_some_and(|m| m["path"] == *want) { let _ = fs::remove_dir_all(p); }
    }
}

/// A file's columns, building the cache the first time.
pub fn mapped(path: &Path, progress: Progress) -> Res<Mapped> {
    let out = cache_dir(path)?;
    if !out.join("meta.json").exists() {
        fs::create_dir_all(cache_root()).map_err(|e| e.to_string())?;
        build(path, &out, progress)?;
        drop_stale(&out, path);
    }
    let meta = read_meta(&out).ok_or("the cache of this file cannot be read; delete it and open the file again")?;
    let list = |k: &str| meta[k].as_array().into_iter().flatten().filter_map(|v| v.as_str().map(str::to_owned)).collect::<Vec<_>>();
    let rows = meta["rows"].as_u64().unwrap_or(0) as usize;
    let base_rows = meta["base_rows"].as_u64().unwrap_or(0) as usize;
    let mut cols = vec![];
    for (key, want) in list("keys").into_iter().map(|k| (k, rows)).chain(list("base_keys").into_iter().map(|k| (format!("base_{k}"), base_rows))) {
        let c = Col::Map(Arc::new(map(&out.join(format!("{key}.f8")))?));
        if c.len() != want || want == 0 {
            return Err(format!("the cache of this file is damaged; delete {} and open it again", out.display()));
        }
        cols.push((key, c));
    }
    let kind = if meta["kind"] == "tick" { Kind::Tick } else { Kind::Ohlc };
    let m = Mapped { name: meta["name"].as_str().unwrap_or("").to_owned(), kind, rows, base_rows, cols };
    for need in ["ts", if kind == Kind::Tick { "price" } else { "close" }] {
        if m.get(need).is_none() { return Err(format!("the cache of this file has no {need} column")) }
    }
    Ok(m)
}
