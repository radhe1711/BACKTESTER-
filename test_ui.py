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
w = A.MainWindow(); w.resize(1400, 860); w.show(); qa.processEvents(); w.timer.stop()
w.load(files)
while w._futures:
    w._drain(); qa.processEvents()
assert len(w.wmodel.feeds) == len(files), (len(w.wmodel.feeds), len(files))
assert len(w.windows) == len(files), "<=8 files should auto-chart"
w.speed.setValue(40); w.playing = True
for _ in range(120):
    w._frame(); qa.processEvents()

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
    w._frame(); qa.processEvents()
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
    w.playing = True; w._frame(); qa.processEvents()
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
    w._frame(); qa.processEvents()
assert w.clock.events > before, "nothing replayed with no charts open"
w.pick_files = pick

# the wall draws every market in one widget, and a pick opens that market
w.toggle_wall(); qa.processEvents()
assert w.on_wall
for _ in range(20):
    w._frame(); qa.processEvents()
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
assert not w.windows, "past AUTO_CHART nothing should auto-chart"
assert w.on_wall, "many markets did not open the wall"
assert w.a_wall.text() == "Charts"
print(f"  {len(files)} files with AUTO_CHART=1 -> wall view")

# a real double-click on the wall -- the GPU wall is a native window, so the
# event has to survive the window container to get here at all
w.playing = True
for _ in range(30):
    w._frame(); qa.processEvents()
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
    w._frame(); qa.processEvents()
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
print(chr(10) + "all checks passed")
