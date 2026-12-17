"""UI self-check: python test_ui.py   (needs sample_data/, run make_samples.py first)

Drives the real window headlessly: load, watch list, charts on demand, the
off-screen paint skip, timeframe switching, step, restart, the GPU toggle.
"""
import os, sys, glob

import numpy as np
from PySide6 import QtCore, QtGui, QtTest, QtWidgets

import app as A

qa = QtWidgets.QApplication([])
A.style_app(qa)
D = os.path.join(os.path.dirname(os.path.abspath(__file__)), "sample_data")
files = sorted(f for f in glob.glob(os.path.join(D, "*")) if "BIG_1s" not in f)
# The replay is paced by real time now, so a headless loop has to say how long
# a frame took; otherwise 120 frames in 2 ms replay 2 ms of market.
FRAME = 1.0 / 60

w = A.MainWindow(); w.resize(1400, 860); w.show(); qa.processEvents(); w.timer.stop()


def fill(rows=1_000_000):
    """Hand every feed its whole file.

    The frame loop's row budget adapts to the machine it is on, so counting on
    it for a bar count makes this test flaky -- it passed under xvfb and failed
    off-screen on the same commit.  The frame loops below still exercise the
    real loop; this only guarantees the bars the assertions need.
    """
    w.clock.step(budget=rows)
    qa.processEvents()


w.load(files)
while w._futures:
    w._drain(); qa.processEvents()
assert len(w.wmodel.feeds) == len(files), (len(w.wmodel.feeds), len(files))
assert len(w.windows) == len(files), "<=8 files should auto-chart"
w.set_speed(1e6); w.playing = True   # flat out: this test is about drawing, not pacing
for _ in range(120):
    w._frame(FRAME); qa.processEvents()

# watch list renders every column for every row
m = w.wmodel
cells = [m.data(m.index(r, c)) for r in range(m.rowCount()) for c in range(m.columnCount())]
assert all(x not in (None, "") for x in cells), "blank cell in the watch list"
assert any(x.startswith(("+", "-")) for x in cells if isinstance(x, str) and x[:1] in "+-")

# charts on demand: close one, the market stays and can be reopened
victim = w.windows[0]; feed = victim.feed
victim.parentWidget().close(); qa.processEvents()
assert feed in w.wmodel.feeds and feed in w.clock.feeds, "closing a chart unloaded the market"
assert len(w.windows) == len(files) - 1
w.open_chart(feed); qa.processEvents()
assert len(w.windows) == len(files)
w.open_chart(feed)
assert len(w.windows) == len(files), "reopening must focus, not duplicate"

# a chart off screen must not be repainted
hidden = w.windows[-1]
hidden.parentWidget().showMinimized(); qa.processEvents()
seen = hidden._seen
for _ in range(60):
    w._frame(FRAME); qa.processEvents()
assert hidden._seen == seen, "minimised chart was still being repainted"

# timeframe + view switching on a tick feed
tick = next(m for m in w.windows if m.feed.kind == "tick")
tick.view.setCurrentText("Candles"); qa.processEvents()
n1 = tick.feed.bars.n
tick.tf.setCurrentText("5m"); qa.processEvents()
n5 = tick.feed.bars.n
assert 0 < n5 < n1, (n1, n5)
tick.view.setCurrentText("Quotes"); qa.processEvents()

# step / restart
w.playing = False
before = w.clock.events
w.step_once()
assert w.clock.events > before
w.restart()
assert w.clock.events == 0 and all(f.count == 0 for f in w.wmodel.feeds)
for _ in range(40):
    w.playing = True; w._frame(FRAME); qa.processEvents()
assert w.clock.events > 0, "replay dead after restart"

# gpu toggle swaps the viewport -- but only where OpenGL actually works.  With
# no usable GL the box refuses and the charts stay on the raster engine, which
# is the whole point of the guard in _set_gpu: pyqtgraph would otherwise raise
# inside paint for every curve and draw nothing.
w.gpu.setChecked(True); qa.processEvents()
vp = w.windows[0].chart.viewport().__class__.__name__
if A.gl_usable():
    assert vp == "GraphicsViewGLWidget", vp
    assert w.gpu.isChecked(), "GPU box unticked itself where OpenGL works"
    print("  gpu toggle swapped the viewport to", vp)
else:
    assert vp != "GraphicsViewGLWidget", vp
    assert not w.gpu.isChecked(), "GPU box stayed ticked with no usable OpenGL"
    print("  no usable OpenGL: gpu toggle refused, charts stayed on", vp)
w.gpu.setChecked(False); qa.processEvents()

# Play must run the markets, not ask for files, when no chart is open
w.mdi.closeAllSubWindows(); qa.processEvents()
assert not w.windows and w.wmodel.feeds
asked = []
pick, w.pick_files = w.pick_files, lambda: asked.append(1)
w.playing = False
w.toggle()
assert not asked, "Play opened the file dialog with markets already loaded"
assert w.playing, "Play did not start the replay"
before = w.clock.events
for _ in range(40):
    w._frame(FRAME); qa.processEvents()
assert w.clock.events > before, "nothing replayed with no charts open"
w.pick_files = pick

# the wall draws every market in one widget, and a pick opens that market
w.toggle_wall(); qa.processEvents()
assert w.on_wall
for _ in range(20):
    w._frame(FRAME); qa.processEvents()
w.wall.update(); qa.processEvents()
assert len(w.wall.cells) == len(w.wmodel.feeds), (len(w.wall.cells), len(w.wmodel.feeds))
w._pick_from_wall(w.wall.cells[1][1]); qa.processEvents()
assert not w.on_wall and len(w.windows) == 1

# chart-all opens one window per market
w.chart_all()
while w._to_chart:
    w._chart_some(); qa.processEvents()
assert len(w.windows) == len(w.wmodel.feeds)
print(f"  wall drew {len(w.wall.cells)} markets; chart-all opened {len(w.windows)}")

w.clear_all(); qa.processEvents()
assert not w.wmodel.feeds and not w.windows and not w.clock.feeds

# more markets than AUTO_CHART: land on the wall, not an empty chart area
A.AUTO_CHART = 1
w.show_wall(False)
w.load(files)
while w._futures:
    w._drain(); qa.processEvents()
fill()
assert not w.windows, "past AUTO_CHART nothing should auto-chart"
assert w.on_wall, "many markets did not open the wall"
assert w.a_wall.text() == "Charts"
print(f"  {len(files)} files with AUTO_CHART=1 -> wall view")

# a real double-click on the wall -- the GPU wall is a native window, so the
# event has to survive the window container to get here at all
w.playing = True
for _ in range(30):
    w._frame(FRAME); qa.processEvents()
assert not w.windows
QtTest.QTest.mouseDClick(w.wall, QtCore.Qt.LeftButton, QtCore.Qt.NoModifier,
                         w.wall.cells[1][0].center())
qa.processEvents()
assert len(w.windows) == 1, "double-click on the wall opened no chart"
assert not w.on_wall, "picking a market should show its chart"
assert w.windows[0].feed is w.wmodel.feeds[1], "opened the wrong market"
print("  double-click on the wall opened its market")
# both wall renderers lay out every market, and the raster one draws it
w.playing = True                      # a market has no bars until the clock moves
for _ in range(30):
    w._frame(FRAME); qa.processEvents()
cols, rows, cw, ch, want, label, up, has = w.wall._layout(w.wmodel.feeds, 800, 600)
assert has.all(), "a loaded market produced no points"
assert np.isfinite(w.wall._xs[:, :want]).all()
ys = w.wall._ys[has][:, :want]
assert np.isfinite(ys[:, -1]).all(), "newest point missing"   # older ones may be
assert ((ys >= -1) & (ys <= 601))[np.isfinite(ys)].all(), "points outside the widget"
assert len(w.wall.cells) == len(w.wmodel.feeds)
cpu = A.WallView(lambda: w.wmodel.feeds)
cpu.resize(800, 600)
cpu.render(QtGui.QPixmap(cpu.size()))          # raises if the paint path is broken
assert len(cpu.cells) == len(w.wmodel.feeds)
print(f"  wall backend {w.wall.backend}, raster fallback drew "
      f"{len(cpu.cells)} cells at {cw:.0f}x{ch:.0f}px")

# candles are batched: one wick call and one body call per direction
ci = A.CandleItem()
x = np.arange(6, dtype="float64")
o = np.array([10.0, 11, 12, 13, 12, 11]); c = o + 0.4
ci.set_data(x, o, c + 1.0, o - 1.0, c)
assert len(ci._batches) == 2, len(ci._batches)         # all rising: wicks + bodies
assert all(poly.count() == 12 for poly, _ in ci._batches)
assert ci.boundingRect().height() > 0
ci.set_data(x, o, o + 1.0, o - 1.0, o.copy())          # every bar a doji
assert all(poly.count() for poly, _ in ci._batches), "doji bodies vanished"
mixed = np.array([10.0, 9, 11, 8, 12, 7])
ci.set_data(x, o, np.maximum(o, mixed) + 1, np.minimum(o, mixed) - 1, mixed)
assert len(ci._batches) == 4, "up and down should be four batches"
print("  candles batched into 4 polylines")

print(f"  retimeframe {n1} -> {n5} bars")

# indicators: on one chart, then on every chart
mw = w.windows[0]
assert not mw._osc, "no oscillator panes before any indicator"

mw.set_indicators([("SMA", 20)])
qa.processEvents()
assert not mw._osc, "a price overlay must not open an oscillator pane"
sma = mw._ind_curves["SMA 20"][0].getData()[1]
assert sma is not None and np.isfinite(sma).any(), "SMA drew nothing"

mw.set_indicators([("SMA", 20), ("RSI", 14), ("Rate of Change %", 7)])
qa.processEvents()
# each oscillator gets a pane of its own: sharing one would flatten whichever
# has the smaller range onto the floor
assert set(mw._osc) == {"RSI", "Rate of Change %"}, sorted(mw._osc)
assert not mw.chart.getPlotItem().getAxis("bottom").style["showValues"], \
    "two time axes would be drawn"
shown = [n for n, (c, _) in mw._osc.items()
         if c.getPlotItem().getAxis("bottom").style["showValues"]]
assert len(shown) == 1, f"exactly one pane should carry times, got {shown}"
rsi = mw._ind_curves["RSI 14"][0].getData()[1]
rsi = rsi[np.isfinite(rsi)]
assert rsi.size and 0 <= rsi.min() and rsi.max() <= 100, "RSI out of range on the chart"
assert mw._ind_curves["RSI 14"][1] is mw._osc["RSI"][1], "RSI left its own pane"
assert mw._ind_curves["ROC 7"][1] is mw._osc["Rate of Change %"][1], "ROC in the wrong pane"
assert mw._ind_curves["SMA 20"][1] is mw.chart.getPlotItem(), "SMA left the price pane"
print(f"  {len(mw._ind_curves)} curves, {len(mw._osc)} oscillator panes, one axis labelled")

# two oscillators on very different scales must not share a Y range
mw.set_indicators([("RSI", 14), ("Hurst Exponent", 100)])
qa.processEvents(); mw.refresh(force=True); qa.processEvents()
ranges = {n: c.getPlotItem().getViewBox().viewRange()[1] for n, (c, _) in mw._osc.items()}
assert ranges["RSI"][1] > 10 > ranges["Hurst Exponent"][1], \
    f"panes share a scale: {ranges}"
print(f"  RSI pane {ranges['RSI'][0]:.0f}..{ranges['RSI'][1]:.0f}, "
      f"Hurst pane {ranges['Hurst Exponent'][0]:.2f}..{ranges['Hurst Exponent'][1]:.2f}")

mw.set_indicators([])
qa.processEvents()
assert not mw._osc, "panes should go when the last oscillator does"
assert mw.chart.getPlotItem().getAxis("bottom").style["showValues"], \
    "the price axis must take its times back"

w.indicators = [("EMA", 50)]
for win in w.windows:
    win.set_indicators(w.indicators)
qa.processEvents()
assert all("EMA 50" in win._ind_curves for win in w.windows), "apply-to-all missed a chart"
print(f"  apply to all reached {len(w.windows)} charts")

before = len(w.windows)
w.open_chart(w.wmodel.feeds[-1])
qa.processEvents()
if len(w.windows) > before:
    assert "EMA 50" in w.windows[-1]._ind_curves, "a new chart missed the shared indicators"
    print("  a newly opened chart inherited them")

# the throttle: indicators must not recompute on every frame, and a changed
# bar window must force them to anyway
mw.set_indicators([("SMA", 20)])
qa.processEvents()
calls = []
real = A.ta.compute
A.ta.compute = lambda *a, **k: (calls.append(1), real(*a, **k))[1]
try:
    for _ in range(50):
        mw.refresh(force=True)
    throttled = len(calls)
    assert throttled <= 3, f"indicators recomputed {throttled} times in 50 frames"
    mw._ind_key = None                       # what a new bar does
    mw.refresh(force=True)
    assert len(calls) > throttled, "a new bar window must force a recompute"
finally:
    A.ta.compute = real
print(f"  throttle: {throttled} recomputes in 50 frames, new bars still force one")

# quotes view has no bars to compute from, and must not raise
if mw.feed.kind == "tick":
    mw.set_indicators([("RSI", 14)])
    mw.view.setCurrentText("Quotes"); qa.processEvents(); mw.refresh(force=True)
    mw.view.setCurrentText("Candles"); qa.processEvents(); mw.refresh(force=True)
    print("  switching to Quotes and back is clean")

# the drawn window, not the whole file -- and the axis must still read right
tickw = next((x for x in w.windows if x.feed.kind == "tick"), None)
if tickw is not None:
    tickw.feed.i = tickw.feed.n
    tickw.set_indicators([("SMA", 20), ("RSI", 14)])
    tickw.view.setCurrentText("Candles")
    tickw.follow.setChecked(True); tickw._changed(); qa.processEvents()
    at = [320, 400, 480]
    want = tickw.axis.tickStrings(at, 1, 1)
    assert any(want), "no time labels while following"

    # Follow off: the window comes off the viewbox, so the axis is a slice and
    # carries an offset.  Same x must still name the same minute.
    tickw.follow.setChecked(False); tickw._changed()
    tickw.chart.getPlotItem().getViewBox().setXRange(300, 520, padding=0)
    for _ in range(4):
        qa.processEvents()
    got = tickw.axis.tickStrings(at, 1, 1)
    assert got == want, f"panned axis disagrees: {got} vs {want}"

    # and it must really be a window, not the file
    total = tickw.feed.bar_count
    tickw.set_indicators([])                 # no run-up to widen it
    tickw.chart.getPlotItem().getViewBox().setXRange(total - 150, total, padding=0)
    for _ in range(4):
        qa.processEvents()
    tickw._dirty = True; tickw.refresh()
    assert tickw.axis.ts.size < total, (
        f"panned chart still read all {total} bars ({tickw.axis.ts.size})")
    print(f"  panned window: {tickw.axis.ts.size} of {total} bars, axis labels unchanged")
    tickw.follow.setChecked(True); tickw._changed(); qa.processEvents()

# one frame rate everywhere: timer, clock and frame budget must agree, or the
# budget throttles against a rate the timer never keeps
assert w.timer.interval() == w.interval, (w.timer.interval(), w.interval)
assert abs(1000.0 / w.fps - w.interval) < 1e-9, (w.fps, w.interval)
assert abs(w.clock.fps - w.fps) < 1e-9, (w.clock.fps, w.fps)
assert 24 <= w.fps <= 480, f"implausible frame rate {w.fps}"
assert A.screen_fps(default=77.0) >= 24, "a driver reporting 0 must fall back"

print(f"  frame rate {w.fps:.0f} Hz, timer {w.interval} ms, clock in step")

# workspaces: save a session, tear it down, put it back
import json as _json, tempfile as _tmp
ws_path = os.path.join(_tmp.mkdtemp(), "session.mrw")
mw = w.windows[0]
mw.tf.setCurrentText("5m")
mw.set_indicators([("EMA", 50), ("Hurst Exponent", 100)])
mw.follow.setChecked(False); mw._changed()
w.indicators = [("SMA", 20)]
w.speed.setValue(37)
qa.processEvents()

saved = {"version": 1, "files": [f.path for f in w.wmodel.feeds],
         "indicators": [list(x) for x in w.indicators], "speed": w.speed.value(),
         "mode": w.mode.currentText(), "wall": w.on_wall,
         "charts": [{"path": x.feed.path, "tf": A.TIMEFRAMES[x.tf.currentIndex()][1],
                     "view": x.view.currentText(), "follow": x.follow.isChecked(),
                     "indicators": [list(i) for i in x.inds]} for x in w.windows]}
with open(ws_path, "w") as fh:
    _json.dump(saved, fh)
want_charts = len(saved["charts"])

w.mdi.closeAllSubWindows()
w.indicators = []
w.speed.setValue(1)
qa.processEvents()
assert not w.windows, "charts should be gone"

w.open_workspace(ws_path)
while w._futures:
    w._drain(); qa.processEvents()
qa.processEvents()
assert len(w.windows) == want_charts, (len(w.windows), want_charts)
assert w.speed.value() == 37, w.speed.value()
assert w.indicators == [("SMA", 20)], w.indicators
back = next(x for x in w.windows if x.feed.path == mw.feed.path)
assert back.tf.currentText() == "5m", back.tf.currentText()
assert back.inds == [("EMA", 50), ("Hurst Exponent", 100)], back.inds
assert not back.follow.isChecked(), "Follow was saved off"

# reopening the same files must not duplicate the watch list
before = len(w.wmodel.feeds)
w.load([f.path for f in w.wmodel.feeds])
while w._futures:
    w._drain(); qa.processEvents()
assert len(w.wmodel.feeds) == before, (len(w.wmodel.feeds), before)

# a workspace naming files that have gone must warn, not crash
missing = os.path.join(os.path.dirname(ws_path), "gone.mrw")
with open(missing, "w") as fh:
    _json.dump({"version": 1, "files": ["/nowhere/at/all.csv"], "charts": []}, fh)
QtWidgets.QMessageBox.warning = staticmethod(lambda *a, **k: None)
w.open_workspace(missing)

# A .mrw is JSON the README says to edit, so a typo in it must never raise.
# open_workspace used to crash after closeAllSubWindows had already run, which
# left the charts shut and nothing restored -- and PySide6 only prints the
# traceback, which a double-clicked app has no console for.
w.open_workspace(ws_path)
for _ in range(2000):
    w._drain(); qa.processEvents()
    if not w._futures:
        break
good = w.wmodel.feeds[0].path
intact = (len(w.windows), list(w.indicators), w.speed.value())
assert intact[0] and intact[1], "nothing to protect: the good workspace restored nothing"


def reopen(obj):
    """Write obj as a .mrw, open it, and settle.  Must not raise."""
    bad = os.path.join(os.path.dirname(ws_path), "bad.mrw")
    with open(bad, "w") as fh:
        _json.dump(obj, fh)
    w.open_workspace(bad)
    for _ in range(2000):
        w._drain(); qa.processEvents()
        if not w._futures:
            break


# Nothing in these can be read, so they must warn and leave the session alone.
for name, broken in (("speed is not a number", {"files": [good], "speed": "fast"}),
                     ("the file is not an object", [1, 2, 3])):
    reopen(broken)
    assert (len(w.windows), list(w.indicators), w.speed.value()) == intact, name

# These are readable once the malformed parts are dropped, so they apply -- with
# the bad parts gone rather than the whole restore lost.
for name, broken in (("indicators is a number", {"files": [good], "indicators": [5]}),
                     ("charts holds a string", {"files": [good], "charts": ["oops"]}),
                     ("a chart's indicators is a number",
                      {"files": [good], "charts": [{"path": good, "indicators": [7]}]})):
    reopen(broken)
    assert w.indicators == [], name
    assert all(isinstance(n, str) and 1 <= k <= A.IND_PERIOD_MAX
               for n, k in w.indicators), name
    assert 1 <= w.speed.value() <= 100, name
print("  workspace: two unreadable files warn, three malformed ones drop the bad part")

# put the good session back for what follows
w.open_workspace(ws_path)
for _ in range(2000):
    w._drain(); qa.processEvents()
    if not w._futures:
        break
assert (len(w.windows), list(w.indicators), w.speed.value()) == intact, "restore after the bad ones"

# a period from a .mrw has to stay inside what the dialog allows: WARMUP(n) is
# 15n bars of run-up, so a million would drag the whole file into every repaint
assert A.ind_specs([["SMA", 10 ** 9]]) == [("SMA", A.IND_PERIOD_MAX)]
assert A.ind_specs([["SMA", 0]]) == [("SMA", 1)]
assert A.ind_specs("not a list") == [] and A.ind_specs(None) == []
print(f"  workspace: {want_charts} charts restored with timeframe, indicators and follow")

# -- the tester ---------------------------------------------------------------
# The dialog is modal, so the run is driven the way open_tester drives it:
# submit to the pool, then let the timer slot pick it up.
import tester as bt

# One pool converts files and runs strategies both, so a run started during an
# import was job 500 of 500 and waited for every file -- while the status bar
# said TESTING, because that branch comes first.  Refuse it instead.
told = []
QtWidgets.QMessageBox.information = staticmethod(lambda *a, **k: told.append(a[-1]))
w._futures = [("not-really-loading.csv", None)]
w.open_tester()
assert w._test is None, "a run must not start while files are loading"
assert told and "loading" in told[-1], told
w._futures = []
print("  tester: refused while files are still loading")

tw = next(m for m in w.windows if m.feed.kind == "tick")
tw.view.setCurrentText("Candles")
tw.tf.setCurrentText("1m")
tw.follow.setChecked(True)
qa.processEvents()

dlg = A.TesterDialog(w, w.wmodel.feeds, lambda f: 60)
assert dlg.market.count() == len(w.wmodel.feeds)
dlg.strategy.setText(os.path.join(os.path.dirname(os.path.abspath(__file__)),
                               "strategies", "sma_cross.py"))
dlg.rules.setPlainText("capital = 100000\nsize = 20%")
_, _, rules_text, feed, tf = dlg.picked()
assert tf == 60.0, tf
# a bar file cannot be rebucketed, so its timeframe box must be locked
for i, f in enumerate(w.wmodel.feeds):
    dlg.market.setCurrentIndex(i)
    assert dlg.tf.isEnabled() == (f.kind == "tick"), f.name
# OK loads the strategy once and hands the function over, so open_tester has
# no reason to import the file again.  A strategy that prints, writes a log or
# loads a model at module level would otherwise do it twice per run.
dlg._check()
strategy = dlg.picked()[1]
assert callable(strategy), "OK must hand over the loaded signal()"

counted = os.path.join(_tmp.mkdtemp(), "counted.py")
marks = counted + ".runs"
open(counted, "w").write("open(%r, 'a').write('x')\n"
                         "def signal(bars, pos):\n    return 0\n" % marks)
# A run on the untouched rules is the mistake that cost a whole 10-year
# backtest: every trade sized at "100% of 100,000" on an account that was
# really 10 M.  Nothing on screen said so, so now it asks.
asked = []
_was_q = QtWidgets.QMessageBox.question
QtWidgets.QMessageBox.question = staticmethod(
    lambda *a, **k: (asked.append(a[-1]), QtWidgets.QMessageBox.Yes)[1])
try:
    probe = A.TesterDialog(w, w.wmodel.feeds, lambda f: 60)
    probe.strategy.setText(counted)
    probe.rules.setPlainText("")
    probe._check()
    assert callable(probe.picked()[1])
    ran = open(marks).read()
    assert ran == "x", f"the strategy file ran {len(ran)} times, want 1"
    print("  the strategy file is imported once per run, not twice")
    assert asked and "defaults" in asked[-1], asked
    assert "100,000.00" in asked[-1] and "100%" in asked[-1], asked[-1]
    print("  tester: an untouched rules box is queried before the run")

    # The same box, but the strategy carries its own RULES.  They are used, so
    # that a strategy which only makes sense at one size cannot be run at the
    # default one by forgetting to type it.
    owned = os.path.join(_tmp.mkdtemp(), "owned.py")
    open(owned, "w").write('RULES = """capital = 5000000\nsize = 2 lots\n'
                           'lot size = 100000\n"""\n'
                           "def signal(bars, pos):\n    return 0\n")
    asked.clear()
    own = A.TesterDialog(w, w.wmodel.feeds, lambda f: 60)
    own.strategy.setText(owned)
    own._check()                      # the box is still the untouched template
    got = bt.parse_rules(own.picked()[2])[0]
    assert (got["capital"], got["size"], got["lot size"]) == (5000000.0, "2 lots", 100000.0), got
    assert not asked, "the strategy's own rules are not the defaults, so nothing to ask"
    print("  tester: a RULES block in the strategy fills the rules box")

    # Typed rules win: the block is a default, not a lock.
    typed = A.TesterDialog(w, w.wmodel.feeds, lambda f: 60)
    typed.strategy.setText(owned)
    typed.rules.setPlainText("capital = 123456")
    typed._check()
    assert bt.parse_rules(typed.picked()[2])[0]["capital"] == 123456.0
    print("  tester: a typed rule beats the strategy's own")
finally:
    QtWidgets.QMessageBox.question = _was_q
probe.deleteLater()
own.deleteLater()
typed.deleteLater()
dlg.deleteLater()

rules, unknown = bt.parse_rules(rules_text)
assert not unknown
if w._pool is None:
    from concurrent.futures import ThreadPoolExecutor
    w._pool = ThreadPoolExecutor(max_workers=2)
w._test = (w._pool.submit(w._run_test, tw.feed, 60.0, strategy, rules, "sma_cross.py"),
           tw.feed, 60.0)
reports = []
A.TesterReport.show = lambda self: reports.append(self)
for _ in range(2000):
    w._drain_test(); qa.processEvents()
    if w._test is None:
        break
assert w._test is None, "the run never finished"
assert len(reports) == 1, reports
rep = reports[0]
res = rep.res
assert res.trades, "the sample strategy found no trades on the sample data"
assert res.equity.size == res.bars and np.isfinite(res.equity).all()
assert tw.trades is res.trades and tw.trade_tf == 60.0

# the marks are only the trades the replay has reached, inside the drawn window
def marks():
    n = 0
    for it in tw._marks.values():
        xs = it.getData()[0]
        n += 0 if xs is None else len(xs)
    return n

w.restart(); tw._dirty = True; tw.refresh(force=True); qa.processEvents()
assert marks() == 0, "marks showed before the replay reached them"
w.playing = True
nbars = res.bars
while tw.feed.bar_count < nbars and not tw.feed.eof:
    w.clock.step(budget=20000)
tw._dirty = True; tw.refresh(force=True); qa.processEvents()
shown = marks()
assert shown, "no marks once the whole file had played"
lo, hi = tw._window(tw.feed.bar_count, tw.chart.view_bars)
inside = sum(1 for t in res.trades if lo <= t["entry_i"] < hi) + \
         sum(1 for t in res.trades if lo <= t["exit_i"] < hi)
assert shown == inside, (shown, inside)
assert shown <= 2 * len(res.trades)

# a timeframe change makes the marks stale, so they must go
tw.tf.setCurrentText("5m"); qa.processEvents()
assert marks() == 0, "stale marks survived a timeframe change"
tw.tf.setCurrentText("1m"); qa.processEvents()
tw._dirty = True; tw.refresh(force=True); qa.processEvents()
assert marks() == inside, "marks did not come back on the matching timeframe"
print(f"  tester: {len(res.trades)} trades, {shown} marks in the drawn window, "
      f"stale marks dropped on a timeframe change")

# the report's two downloads must write the user's file where they chose
import tempfile as _tf
out = _tf.mkdtemp()
asked = []
def fake_save(parent, caption, path, filt):
    asked.append(caption)
    return os.path.join(out, os.path.basename(path)), filt
QtWidgets.QFileDialog.getSaveFileName = staticmethod(fake_save)
rep.save_trades(); rep.save_equity()
files = sorted(os.listdir(out))
assert len(files) == 2, files
log = open(os.path.join(out, [f for f in files if "trades" in f][0])).read()
curve = open(os.path.join(out, [f for f in files if "equity" in f][0])).read()
assert len(log.strip().splitlines()) == len(res.trades) + 1
assert len(curve.strip().splitlines()) == res.ts.size + 1
assert log.startswith("no,side,entry_time,exit_time") and curve.startswith("time,equity")
assert len(asked) == 2 and all("Save" in c for c in asked)
print(f"  tester: saved {files[0]} and {files[1]} where the dialog was pointed")

# a strategy file that cannot work must be refused before anything runs
bad = os.path.join(out, "nosignal.py")
open(bad, "w").write("x = 1\n")
try:
    bt.load_strategy(bad)
except bt.StrategyError as exc:
    assert "no signal" in str(exc)
else:
    raise AssertionError("a file with no signal() was accepted")
print("  tester: a file with no signal() is refused with an explanation")

# ------------------------------------------------------------- forward test
# The strategy trades as the replay plays: a bar only once it has closed, the
# chart marks arriving with it, and the end of the file giving the backtest's
# own trades.
sma_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "strategies", "sma_cross.py")
reports.clear()
w.restart()
w._start_live(tw.feed, 60.0, bt.load_strategy(sma_path), rules, sma_path)
L = w._live
assert L is not None and w.a_stop_test.isEnabled()
assert L["live"].at == 0 and not L["live"].res.trades, "traded before the replay moved"
mid = None
while not tw.feed.eof:
    w.clock.step(budget=97)
    w._tick_live()
    if w._live is None:
        break
    live = w._live["live"]
    closed = w._closed(tw.feed, w._live["ts"])
    assert live.at < max(closed, 1), "the strategy traded a bar that had not closed"
    if mid is None and len(live.res.trades) >= 3:
        mid = len(live.res.trades)
        w._update_status()
        assert "TEST" in w.sim.text() and "trades" in w.sim.text(), w.sim.text()
        tw._dirty = True; tw.refresh(force=True); qa.processEvents()
        assert marks() > 0, "no live marks on the chart"
        # Restart rewinds, and the forward test starts over with it
        w.restart()
        assert w._live is not None and w._live["live"].at == 0
        assert not w._live["live"].res.trades, "trades survived a restart"
w._tick_live()
assert mid, "the forward test never traded"
assert w._live is None and not w.a_stop_test.isEnabled(), "the end of the file must end the test"
assert len(reports) == 1, reports
fwd = reports[0].res
assert fwd.live and "forward test" in reports[0].windowTitle()
assert [(t["entry_i"], t["exit_i"], t["side"]) for t in fwd.trades] == \
       [(t["entry_i"], t["exit_i"], t["side"]) for t in res.trades], "forward test != backtest"
assert np.allclose([t["pnl"] for t in fwd.trades], [t["pnl"] for t in res.trades])

# Started mid-file, it trades nothing before the bar it was switched on at,
# and Stop Test reports what it has so far.
reports.clear()
w.restart()
w.clock.step(budget=tw.feed.n // 2)
start = w._closed(tw.feed, np.asarray(tw.feed.all_bars()["ts"]))
w._start_live(tw.feed, 60.0, bt.load_strategy(sma_path), rules, sma_path)
for _ in range(20):
    w.clock.step(budget=97)
    w._tick_live()
part = w._live["live"]
assert all(t["entry_i"] > start for t in part.res.trades), "history was traded"
w.stop_live()
assert w._live is None and len(reports) == 1
assert "forward test stopped" in reports[0].res.note, reports[0].res.note
assert reports[0].res.equity.size == part.at + 1
print(f"  forward test: {len(fwd.trades)} trades bar by bar, same as the backtest; "
      "restart starts it over; a mid-file start trades no history; Stop reports")

print(chr(10) + "all checks passed")
