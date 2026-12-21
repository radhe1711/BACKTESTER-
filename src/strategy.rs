//! The user's strategy file: Python, holding one function, `signal`.
//!
//! Strategies stay Python because they are the user's own and already
//! written.  The interpreter starts the first time one is opened, and does
//! nothing but answer `signal(bars, pos)`; every fill and figure is Rust.

use std::ffi::{CString, c_int, c_void};
use std::path::Path;

use pyo3::exceptions::PyBufferError;
use pyo3::ffi;
use pyo3::prelude::*;
use pyo3::types::{PyList, PyTuple};

use crate::engine::Bars;
use crate::loader::{Col, Res};

/// The position a strategy wants, and how many times the usual size.
pub type Want = Option<(i32, f64)>;

/// Something that says what position it wants once bar `done - 1` is over.
/// An error reads on from "the strategy ...".
pub trait Signal: Send {
    fn ask(&mut self, done: usize, pos: i32) -> Result<Want, String>;
}

/// A plain function works as a strategy, which is what the tests use.
impl<F: FnMut(usize, i32) -> Result<Want, String> + Send> Signal for F {
    fn ask(&mut self, done: usize, pos: i32) -> Result<Want, String> { self(done, pos) }
}

const HOST: &str = r#"
import sys
import types
import numpy as np

def load(path):
    mod = types.ModuleType("user_strategy")
    mod.__file__ = path
    sys.modules["user_strategy"] = mod
    # Compiled here and not imported: Python's bytecode cache goes by size and
    # the second a file was saved, so a quick edit could run the old one.
    with open(path, "rb") as f:
        exec(compile(f.read(), path, "exec"), mod.__dict__)
    fn = getattr(mod, "signal", None)
    return (fn if callable(fn) else None), str(getattr(mod, "RULES", "") or "")

def bind(fn, cols, n, blank):
    # read-only views of the program's own memory; each keeps its column alive
    ts, o, h, l, c, v = [np.broadcast_to(np.float64(blank), (n,)) if x is None
                         else np.frombuffer(x, dtype="float64") for x in cols]
    def step(j, pos):
        # a fresh dict of slices that end at the bar just closed, so there is
        # nothing after it to look at
        return fn({"ts": ts[:j], "open": o[:j], "high": h[:j],
                   "low": l[:j], "close": c[:j], "vol": v[:j]}, pos)
    return step
"#;

/// A column lent to Python without copying it.
#[pyclass(frozen)]
struct Lent { col: Col, shape: [ffi::Py_ssize_t; 1], strides: [ffi::Py_ssize_t; 1] }

#[pymethods]
impl Lent {
    unsafe fn __getbuffer__(slf: Bound<'_, Self>, view: *mut ffi::Py_buffer, flags: c_int) -> PyResult<()> {
        if view.is_null() { return Err(PyBufferError::new_err("no view")) }
        if flags & ffi::PyBUF_WRITABLE == ffi::PyBUF_WRITABLE { return Err(PyBufferError::new_err("read-only")) }
        let me = slf.get();
        // SAFETY: `obj` holds a reference to this object, which owns the
        // column, so the pointers live as long as the view does.
        unsafe {
            (*view).buf = me.col.as_ptr() as *mut c_void;
            (*view).len = (me.col.len() * 8) as ffi::Py_ssize_t;
            (*view).itemsize = 8;
            (*view).readonly = 1;
            (*view).ndim = 1;
            (*view).format = if flags & ffi::PyBUF_FORMAT != 0 { c"d".as_ptr() as *mut _ } else { std::ptr::null_mut() };
            (*view).shape = me.shape.as_ptr() as *mut _;
            (*view).strides = me.strides.as_ptr() as *mut _;
            (*view).suboffsets = std::ptr::null_mut();
            (*view).internal = std::ptr::null_mut();
            (*view).obj = slf.clone().into_any().into_ptr();
        }
        Ok(())
    }
}

fn host(py: Python<'_>) -> PyResult<Bound<'_, PyModule>> {
    let code = CString::new(HOST).expect("no NUL in it");
    PyModule::from_code(py, &code, c"host.py", c"market_replay_host")
}

/// A loaded strategy file.
pub struct Strategy { path: std::path::PathBuf, func: Py<PyAny>, pub rules: String }

impl Strategy {
    /// Import the file.  It is ordinary Python and runs with this program's
    /// privileges: only open one you wrote or trust.
    pub fn load(path: &Path) -> Res<Strategy> {
        let name = path.file_name().unwrap_or_default().to_string_lossy().into_owned();
        if !path.is_file() { return Err(format!("no such file: {}", path.display())) }
        Python::initialize();
        Python::attach(|py| {
            let host = host(py).map_err(|e| format!("Python could not start its numpy: {e}"))?;
            let got = host.getattr("load").and_then(|f| f.call1((path.to_string_lossy().into_owned(),)))
                .map_err(|e| format!("{name} failed to load: {e}"))?;
            let (func, rules): (Option<Py<PyAny>>, String) = got.extract().map_err(|e: PyErr| e.to_string())?;
            let func = func.ok_or_else(|| format!("{name} has no signal(bars, pos) function.\n\nA strategy file needs one:\n\n    \
                def signal(bars, pos):\n        return 1 if bars['close'][-1] > bars['close'][-20:].mean() else 0"))?;
            Ok(Strategy { path: path.into(), func, rules })
        })
    }

    /// The same file run afresh, so nothing it kept in globals carries over.
    pub fn again(&self) -> Res<Strategy> { Strategy::load(&self.path) }

    pub fn file(&self) -> String { self.path.file_name().unwrap_or_default().to_string_lossy().into_owned() }

    pub fn on(&self, b: &Bars) -> Res<Box<dyn Signal>> {
        Python::attach(|py| -> PyResult<Box<dyn Signal>> {
            let lend = |c: &Col| Py::new(py, Lent { col: c.clone(), shape: [c.len() as _], strides: [8] });
            let cols = PyList::empty(py);
            for c in [&b.ts, &b.open, &b.high, &b.low, &b.close] { cols.append(lend(c)?)? }
            cols.append(b.vol.as_ref().map(lend).transpose()?)?;
            let blank = if b.tf == crate::engine::TICK { 0.0 } else { f64::NAN };
            let step = host(py)?.getattr("bind")?.call1((&self.func, cols, b.len(), blank))?.unbind();
            Ok(Box::new(Asker { step }))
        }).map_err(|e| e.to_string())
    }
}

struct Asker { step: Py<PyAny> }

impl Signal for Asker {
    fn ask(&mut self, done: usize, pos: i32) -> Result<Want, String> {
        Python::attach(|py| {
            let got = self.step.bind(py).call1((done, pos)).map_err(|e| format!("raised {e}"))?;
            if got.is_none() { return Ok(None) }
            let (side, mult) = if got.is_instance_of::<PyTuple>() || got.is_instance_of::<PyList>() {
                match got.len() {
                    Ok(2) => (got.get_item(0).map_err(|e| e.to_string())?, Some(got.get_item(1).map_err(|e| e.to_string())?)),
                    n => return Err(format!("returned {} values; a pair is (side, size)", n.unwrap_or(0))),
                }
            } else { (got.clone(), None) };
            let bad = |_| format!("returned {}; it must be 1, -1, 0, None or (side, size)",
                                  got.repr().map(|r| r.to_string()).unwrap_or_default());
            // a float or a numpy number counts: 1.0 is long
            let side: f64 = side.extract::<f64>().map_err(bad)?;
            let mult = mult.map_or(Ok(1.0), |m| m.extract::<f64>()).map_err(bad)?;
            if ![-1.0, 0.0, 1.0].contains(&side.trunc()) { return Err(format!("returned {side}; it must be 1, -1, 0 or None")) }
            if !(mult > 0.0 && mult.is_finite()) { return Err(format!("asked for a size of {mult}; it must be above zero")) }
            Ok(Some((side as i32, mult)))
        })
    }
}
