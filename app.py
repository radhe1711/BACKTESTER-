"""Market Replay - multi-market backtesting / replay terminal.

    python app.py [file ...]

One MDI subwindow per market, all driven by a single simulated clock.
"""
from __future__ import annotations

import ctypes
import datetime as dt
from concurrent.futures import ThreadPoolExecutor
import functools
import json
import os
import re
import sys
import time
import warnings

import numpy as np
import pyqtgraph as pg

np.seterr(invalid="ignore")
warnings.filterwarnings("ignore", "All-NaN slice", RuntimeWarning)
from PySide6 import QtCore, QtGui, QtOpenGL, QtWidgets

from engine import BAR_KEYS, Clock, Feed
import tester as bt
import indicators as ta

__version__ = "0.7.0"

FPS = int(os.environ.get("MARKET_REPLAY_FPS", "0"))     # 0 asks the screen
WATCH_HZ = int(os.environ.get("MARKET_REPLAY_WATCH_HZ", "5"))  # readable, not smooth
IND_HZ = int(os.environ.get("MARKET_REPLAY_IND_HZ", "10"))     # indicators move slowly
AUTO_CHART = 8    # open this many files as charts; past that, watch list only
# An indicator period is bars of run-up: WARMUP(n) is 15n, and the chart reads
# the drawn window plus that.  Bound it, or a .mrw naming a period of a million
# drags the whole file into every repaint.
IND_PERIOD_MAX = 5000
STEP_SHARE = 0.22     # share of a frame the data step may use ...
PAINT_SHARE = 0.75    # ... and the share drawing may use. Measured separately:
                      # one budget for both let the data step starve the charts.
# Claude's palette: warm neutrals, clay accent, no cold blues. --light for the
# daylight version of the same hues.
THEMES = {
    "light": dict(CANVAS="#E6E3D8", BG="#FAF9F5", PANEL="#F2F0E8", PLOT="#FDFCF9",
                  FG="#23221F", DIM="#84817A", GRID="#E8E4D9", LINE="#DCD7C9",
                  ACCENT="#C96442", ACCENT_HI="#B0523A", ON_ACCENT="#FDFCF9",
                  UP="#1F7A5C", DOWN="#C2593A", BID="#1F7A5C", ASK="#C2593A",
                  LAST="#8C8880", MARK="#3C3A36"),
    "dark":  dict(CANVAS="#121211", BG="#1F1E1D", PANEL="#272625", PLOT="#1C1B1A",
                  FG="#F2F0E9", DIM="#938F86", GRID="#2E2C29", LINE="#3B3834",
                  ACCENT="#D97757", ACCENT_HI="#E68E6F", ON_ACCENT="#1A1917",
                  UP="#5FA98A", DOWN="#E0785C", BID="#5FA98A", ASK="#E0785C",
                  LAST="#8E8A82", MARK="#CFCBC1"),
}
DARK_UI = "--light" not in sys.argv
_T = THEMES["dark" if DARK_UI else "light"]
CANVAS, BG, PANEL, PLOT = _T["CANVAS"], _T["BG"], _T["PANEL"], _T["PLOT"]
FG, DIM, GRID, LINE = _T["FG"], _T["DIM"], _T["GRID"], _T["LINE"]
ACCENT, ACCENT_HI, ON_ACCENT = _T["ACCENT"], _T["ACCENT_HI"], _T["ON_ACCENT"]
UP, DOWN, BID, ASK = _T["UP"], _T["DOWN"], _T["BID"], _T["ASK"]
LAST, MARK = _T["LAST"], _T["MARK"]
# Indicator curves, in theme order. Warm hues only, like the rest of the palette.
INDC = (("#D97757", "#5FA98A", "#D9A441", "#B98BA5", "#C7B393", "#7FA3B0")
        if DARK_UI else
        ("#C96442", "#1F7A5C", "#B07A14", "#8E5F7E", "#9A8259", "#4D7A88"))
UI_FONT = "Segoe UI" if sys.platform == "win32" else "Helvetica Neue"
SERIF = "Georgia"                                    # stand-in for Claude's display serif
MONO = "Cascadia Mono" if sys.platform == "win32" else "Menlo"
TIMEFRAMES = [("1s", 1), ("5s", 5), ("15s", 15), ("30s", 30), ("1m", 60), ("5m", 300),
              ("15m", 900), ("30m", 1800), ("1h", 3600), ("4h", 14400), ("1d", 86400)]
FILE_FILTER = ("Market data (*.csv *.txt *.tsv *.parquet *.pq *.feather *.arrow *.json "
               "*.jsonl *.ndjson *.xlsx *.xls *.csv.gz *.gz);;All files (*)")

def _res_dir():
    """Where the program's own files live.

    A PyInstaller build unpacks its bundled data to sys._MEIPASS and leaves
    __file__ pointing at a module path inside the archive, so the two do not
    agree and the plain __file__ lookup finds no icon.  Running from source
    there is no _MEIPASS and both are this file's folder.
    """
    return getattr(sys, "_MEIPASS", os.path.dirname(os.path.abspath(__file__)))


ICON = os.path.join(_res_dir(), "marketreplay.ico")
GPU = "--gpu" in sys.argv   # start with the OpenGL viewport on; also a toolbar toggle
pg.setConfigOptions(antialias=False, background=PLOT, foreground=DIM, useNumba=False,
                    useOpenGL=GPU)


@functools.cache
def blank_icon():
    pm = QtGui.QPixmap(1, 1)
    pm.fill(QtCore.Qt.transparent)
    return QtGui.QIcon(pm)


@functools.cache          # creating a GL context costs ~0.2s; ask once
def gpu_name():
    """The GPU Qt's OpenGL actually got.

    On a dual-GPU laptop opengl32 hands out whichever adapter Windows has set as
    this executable's preference, so this is usually the integrated chip even when
    a discrete card is present -- worth showing rather than assuming.
    """
    surf = QtGui.QOffscreenSurface()
    surf.create()
    ctx = QtGui.QOpenGLContext()
    if not (ctx.create() and ctx.makeCurrent(surf)):
        return "no OpenGL"
    gl = ctypes.CFUNCTYPE(ctypes.c_char_p, ctypes.c_uint)(ctx.getProcAddress("glGetString"))
    name = gl(0x1F01).decode(errors="replace")
    ctx.doneCurrent()
    return name


def fmt_time(t, with_ms=True):
    if t is None or not np.isfinite(t):
        return "--"
    d = dt.datetime.fromtimestamp(float(t), dt.timezone.utc)
    return d.strftime("%Y-%m-%d %H:%M:%S" + (".%f" if with_ms else ""))[: 23 if with_ms else 19]


def fmt_tf(seconds):
    """The name the TF box uses for this bar size, or just the seconds."""
    for name, secs in TIMEFRAMES:
        if abs(secs - seconds) < 1e-9:
            return name
    return f"{seconds:g}s"


def digits_for(px):
    if not np.isfinite(px) or px == 0:
        return 2
    return 5 if abs(px) < 20 else 3 if abs(px) < 2000 else 2


def fmt_px(v, digits=5):
    return "--" if v is None or not np.isfinite(v) else f"{v:,.{digits}f}"


# ------------------------------------------------------------------ chart bits

def bin_bars(x, o, h, l, c, cols):
    """Collapse bars to at most `cols` pixel columns, OHLC-correctly.

    A chart 700 px wide cannot show 5000 candles; drawing them anyway is most
    of the cost of a zoomed-out view.  Returns the candle width to match.
    """
    n = x.size
    if n <= cols:
        return x, o, h, l, c, 0.7
    s0 = np.unique(np.linspace(0, n, cols + 1).astype("int64"))[:-1]
    end = np.append(s0[1:], n) - 1
    step = (x[-1] - x[0]) / max(1, s0.size - 1)
    return (x[s0], o[s0], np.fmax.reduceat(h, s0), np.fmin.reduceat(l, s0),
            c[end], step * 0.7)


class CandleItem(pg.GraphicsObject):
    """Candles as four batched polylines, drawn straight onto the painter.

    The first version drew one QPainter call per candle into a QPicture: 349
    calls and 2.1 ms a refresh, which was most of what a chart cost per frame.
    Wicks and bodies are both vertical lines, so each colour needs one call for
    the wicks and one for the bodies with a pen as wide as a body.  Recording a
    QPicture only to replay it (and asking it for its boundingRect, which
    replays it again) is pure overhead once the drawing is batched.
    """

    def __init__(self):
        super().__init__()
        self._batches = []                 # (QPolygonF, QPen)
        self._rect = QtCore.QRectF()

    @staticmethod
    def _pairs(x0, y0, x1, y1):
        """Interleave two endpoint arrays into the point list drawLines wants."""
        xs = np.empty(x0.size * 2)
        ys = np.empty(x0.size * 2)
        xs[0::2], xs[1::2] = x0, x1
        ys[0::2], ys[1::2] = y0, y1
        return pg.functions.arrayToQPolygonF(xs, ys)

    def set_data(self, x, o, h, l, c, width=0.7):
        self._batches = []
        if x.size:
            ok = np.isfinite(h + l + o + c)
            rising = np.asarray(c >= o)
            # a body thinner than this is a doji: give it a visible minimum
            thin = float(np.nanmax(h) - np.nanmin(l)) * 0.001 or 1e-12
            lo_body = np.minimum(o, c)
            hi_body = np.maximum(lo_body + thin, np.maximum(o, c))
            for mask, colour in ((rising & ok, UP), (~rising & ok, DOWN)):
                if not mask.any():
                    continue
                xm = x[mask]
                wick = QtGui.QPen(QtGui.QColor(colour))
                wick.setCosmetic(True)
                body = QtGui.QPen(QtGui.QColor(colour))
                body.setWidthF(width)              # the body IS a fat wick
                body.setCapStyle(QtCore.Qt.FlatCap)
                self._batches.append((self._pairs(xm, l[mask], xm, h[mask]), wick))
                self._batches.append(
                    (self._pairs(xm, lo_body[mask], xm, hi_body[mask]), body))
            # computed, not measured off a QPicture: boundingRect() replays the
            # whole recording and cost 0.4 ms a refresh on its own
            x0, x1 = float(np.min(x)), float(np.max(x))
            y0, y1 = float(np.nanmin(l)), float(np.nanmax(h))
            self._rect = QtCore.QRectF(x0 - width, y0, (x1 - x0) + 2 * width, y1 - y0)
        else:
            self._rect = QtCore.QRectF()
        self.prepareGeometryChange()
        self.informViewBoundsChanged()
        self.update()

    def paint(self, p, *_):
        for poly, pen in self._batches:
            p.setPen(pen)
            p.drawLines(poly)

    def boundingRect(self):
        return self._rect


class TimeAxis(pg.AxisItem):
    """Bar-index axis labelled with the timestamp of each bar (no weekend gaps)."""

    def __init__(self, *a, **k):
        super().__init__(*a, **k)
        self.ts = np.empty(0)
        self.i0 = 0          # absolute bar index of ts[0]: x is absolute, ts is a window

    def tickStrings(self, values, scale, spacing):
        n = self.ts.size
        if not n:
            return ["" for _ in values]
        seen = [self.ts[i] for i in (int(round(v)) - self.i0 for v in values)
                if 0 <= i < n and np.isfinite(self.ts[i])]
        span = float(seen[-1] - seen[0]) if len(seen) > 1 else 0.0
        fmt = ("%Y-%m" if span > 180 * 86400 else "%m-%d" if span > 2 * 86400
               else "%d %H:%M" if span > 3 * 3600 else "%H:%M:%S")
        out = []
        for v in values:
            i = int(round(v)) - self.i0
            if 0 <= i < n and np.isfinite(self.ts[i]):
                out.append(dt.datetime.fromtimestamp(float(self.ts[i]), dt.timezone.utc).strftime(fmt))
            else:
                out.append("")
        return out


def screen_fps(default=60.0):
    """Frames a second the screen can actually show.

    The loop used to run at a hardcoded 144, which on a 60 Hz panel is two and
    a half frames of data stepping and chart painting per frame anybody sees.
    It did not even match itself: the timer got int(1000 / 144) = 6 ms, which
    is 166 Hz, while the budget that decides how much work a frame may do was
    computed from 144.  Ask the screen and use one number for both.
    """
    scr = QtGui.QGuiApplication.primaryScreen()
    rate = float(scr.refreshRate()) if scr is not None else 0.0
    # Drivers under a virtual display report 0, or occasionally nonsense.
    return rate if 24.0 <= rate <= 480.0 else default


# The slider is logarithmic, 1x to a million.  Squared was fine when the knob
# meant events a second, but now that it multiplies real time the useful range
# is enormous: practising a scalp wants 1x to 3x, and walking a decade of daily
# bars wants a day a second.  A log scale is fine at the bottom and wide at the
# top; squared was coarse at the bottom and nowhere near wide enough.
SPEED_DECADES = 6.0


def speed_of(v):
    """Slider position (1..100) -> multiplier on real time."""
    return 10.0 ** ((v - 1) / 99.0 * SPEED_DECADES)


def slider_for(mult):
    """Multiplier -> nearest slider position."""
    import math
    return max(1, min(100, round(1 + math.log10(max(1.0, mult)) / SPEED_DECADES * 99)))


def fmt_speed(mult):
    """A multiplier as something readable: 1x, 2.5x, 3,600x, 1,000,000x."""
    return f"{mult:,.0f}x" if mult >= 10 else f"{mult:.2g}x"


def style_plot(chart):
    """House styling for a plot, and its PlotItem back."""
    pi = chart.getPlotItem()
    chart.setBackground(PLOT)
    pi.showGrid(x=True, y=True, alpha=0.45 if DARK_UI else 0.25)
    pi.showAxis("right")
    pi.getAxis("right").setWidth(74)
    pi.hideAxis("left")
    pi.setMenuEnabled(False)
    pi.setClipToView(True)
    for name in ("bottom", "right"):
        ax = pi.getAxis(name)
        ax.setStyle(autoExpandTextSpace=False, showValues=True, tickLength=4)
        ax.setPen(pg.mkPen(LINE))
        ax.setTextPen(pg.mkPen(DIM))
        ax.setTickFont(QtGui.QFont(MONO, 8))
    return pi


class Chart(pg.PlotWidget):
    """Plot whose wheel zooms the number of visible bars while following the tape."""

    def __init__(self, axis):
        super().__init__(axisItems={"bottom": axis})
        self.view_bars = 240
        self.follow = True

    def wheelEvent(self, ev):
        if self.follow:
            factor = 1.25 if ev.angleDelta().y() < 0 else 1 / 1.25
            self.view_bars = int(min(20000, max(20, self.view_bars * factor)))
            ev.accept()
        else:
            super().wheelEvent(ev)


# --------------------------------------------------------------- market window

class IndicatorDialog(QtWidgets.QDialog):
    """Tick the indicators you want and set each period. Used for one chart and
    for every chart at once -- the only difference is the title."""

    def __init__(self, parent, current, title):
        super().__init__(parent)
        self.setWindowTitle(title)
        have = dict(current)
        self.rows = {}

        grid = QtWidgets.QGridLayout()
        grid.setHorizontalSpacing(12)
        grid.setVerticalSpacing(4)
        for row, name in enumerate(ta.REGISTRY):
            box = QtWidgets.QCheckBox(name)
            box.setChecked(name in have)
            spin = QtWidgets.QSpinBox()
            spin.setRange(1, IND_PERIOD_MAX)
            spin.setValue(have.get(name, ta.default_period(name)))
            spin.setToolTip("Period, in bars of the chart's timeframe.")
            where = QtWidgets.QLabel("own pane" if ta.pane_of(name) == "osc" else "on price")
            where.setObjectName("field")
            grid.addWidget(box, row, 0)
            grid.addWidget(spin, row, 1)
            grid.addWidget(where, row, 2)
            self.rows[name] = (box, spin)

        inner = QtWidgets.QWidget()
        inner.setLayout(grid)
        scroll = QtWidgets.QScrollArea()
        scroll.setWidget(inner)
        scroll.setWidgetResizable(True)
        scroll.setMinimumSize(380, 420)

        buttons = QtWidgets.QDialogButtonBox(
            QtWidgets.QDialogButtonBox.Ok | QtWidgets.QDialogButtonBox.Cancel)
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        clear = buttons.addButton("Clear all", QtWidgets.QDialogButtonBox.ResetRole)
        clear.clicked.connect(lambda: [b.setChecked(False) for b, _ in self.rows.values()])

        lay = QtWidgets.QVBoxLayout(self)
        lay.addWidget(scroll)
        lay.addWidget(buttons)

    def picked(self):
        return [(name, spin.value()) for name, (box, spin) in self.rows.items()
                if box.isChecked()]

    @staticmethod
    def pick(parent, current, title):
        """The chosen [(name, period)], or None if the dialog was cancelled."""
        dlg = IndicatorDialog(parent, current, title)
        if dlg.exec() != QtWidgets.QDialog.Accepted:
            return None
        return dlg.picked()


def ind_specs(raw):
    """[(name, period)] out of a workspace's list, dropping anything malformed.

    A .mrw is plain JSON and the README says to edit it, so a typo has to be
    dropped rather than end the restore: "indicators": [5] used to raise
    TypeError ("object of type 'int' has no len()") after the charts had
    already been closed, and PySide6 only prints that -- a double-clicked app
    has no console, so the charts vanished and nothing said why.
    """
    out = []
    for x in raw if isinstance(raw, list) else ():
        if not (isinstance(x, (list, tuple)) and len(x) == 2 and isinstance(x[0], str)):
            continue
        try:
            n = int(x[1])
        except (TypeError, ValueError):
            continue
        out.append((x[0], max(1, min(IND_PERIOD_MAX, n))))
    return out


class TesterDialog(QtWidgets.QDialog):
    """Pick a strategy file, a market, and the rules to trade it under.

    The rules can come from a file or be typed here; the file just fills the
    box, so what you see is always what runs.
    """

    STRATEGY_FILTER = "Python strategy (*.py);;All files (*)"
    RULES_FILTER = "Rules (*.txt *.rules *.cfg *.ini);;All files (*)"

    def __init__(self, parent, feeds, tf_of):
        super().__init__(parent)
        self.setWindowTitle("Tester -- run a strategy on a market")
        self.feeds = list(feeds)
        self.fn = None            # the loaded signal(), set by _check on OK

        self.strategy = QtWidgets.QLineEdit()
        self.strategy.setPlaceholderText("a .py file with a signal(bars, pos) function")
        self.rules_path = QtWidgets.QLineEdit()
        self.rules_path.setPlaceholderText("optional -- or just type the rules below")
        self.rules = QtWidgets.QPlainTextEdit()
        self.rules.setFont(QtGui.QFont(MONO, 9))
        self.rules.setPlainText(self.template())
        self.rules.setMinimumHeight(190)
        # One rule a line, so a wrapped line reads as two rules.  Scroll instead.
        self.rules.setLineWrapMode(QtWidgets.QPlainTextEdit.NoWrap)

        self.market = QtWidgets.QComboBox()
        for f in self.feeds:
            self.market.addItem(f"{f.name}   ({os.path.basename(f.path)})")
        self.tf = QtWidgets.QComboBox()
        self.tf.addItems([n for n, _ in TIMEFRAMES])
        self.market.currentIndexChanged.connect(self._market_changed)
        self._tf_of = tf_of
        self._market_changed(0)

        def browse(line, caption, filt):
            def go():
                path, _ = QtWidgets.QFileDialog.getOpenFileName(
                    self, caption, os.path.dirname(line.text()) or os.path.expanduser("~"), filt)
                if path:
                    line.setText(path)
            return go

        def picker(line, caption, filt):
            btn = QtWidgets.QPushButton("Browse...")
            btn.clicked.connect(browse(line, caption, filt))
            row = QtWidgets.QHBoxLayout()
            row.setContentsMargins(0, 0, 0, 0)
            row.addWidget(line, 1)
            row.addWidget(btn)
            box = QtWidgets.QWidget()
            box.setLayout(row)
            return box

        self.rules_path.textChanged.connect(self._load_rules)

        form = QtWidgets.QFormLayout()
        form.setHorizontalSpacing(12)
        form.addRow("Strategy file", picker(self.strategy, "Strategy file", self.STRATEGY_FILTER))
        form.addRow("Rules file", picker(self.rules_path, "Rules file", self.RULES_FILTER))
        form.addRow("Market", self.market)
        form.addRow("Timeframe", self.tf)
        form.addRow("Rules", self.rules)
        self.live = QtWidgets.QCheckBox("Forward test: trade live as the replay plays")
        self.live.setToolTip(
            "Off: run the whole file now and report at once (a backtest)." + chr(10)
            + "On: the strategy is asked about each bar only once the replay has closed it," + chr(10)
            + "from where the replay is now, so you watch it trade. Bars before that are" + chr(10)
            + "history it can read but not trade. Stop Test reports the run so far.")
        form.addRow("", self.live)

        help_text = "   ".join(f"{k}" for k, _, _ in bt.RULES)
        tip = QtWidgets.QLabel("Rules you can set:  " + help_text +
                               "\nA signal on a bar is filled at the next bar's open. "
                               "Times are UTC.")
        tip.setObjectName("field")
        tip.setWordWrap(True)

        self.buttons = QtWidgets.QDialogButtonBox(
            QtWidgets.QDialogButtonBox.Ok | QtWidgets.QDialogButtonBox.Cancel)
        self.buttons.button(QtWidgets.QDialogButtonBox.Ok).setText("Run")
        self.buttons.accepted.connect(self._check)
        self.buttons.rejected.connect(self.reject)

        lay = QtWidgets.QVBoxLayout(self)
        lay.addLayout(form)
        lay.addWidget(tip)
        lay.addWidget(self.buttons)
        self.setMinimumWidth(560)

    @staticmethod
    def template():
        return ("# Rules. One per line, key = value. Delete a line for its default.\n"
                + "\n".join(f"{k:<13}= {v}{'':<4}# {why}" for k, v, why in bt.RULES))

    def _market_changed(self, i):
        feed = self.feeds[i] if 0 <= i < len(self.feeds) else None
        if feed is None:
            return
        # A bar file has the timeframe its rows have; only ticks can be rebucketed.
        self.tf.setEnabled(feed.kind == "tick")
        want = self._tf_of(feed) or feed.tf
        near = min(TIMEFRAMES, key=lambda nv: abs(nv[1] - want))
        self.tf.setCurrentText(near[0])

    def _load_rules(self, path):
        if path and os.path.isfile(path):
            try:
                self.rules.setPlainText(open(path, encoding="utf-8").read())
            # UnicodeDecodeError is a ValueError, not an OSError: a UTF-8 rules
            # file with a non-English comment used to leave the box empty and
            # say nothing.
            except (OSError, ValueError) as exc:
                QtWidgets.QMessageBox.warning(self, "Rules file", str(exc))

    def _check(self):
        """Refuse to start on a file or a rule that cannot work, and say why."""
        try:
            # Keep what this loads.  Importing runs the file, and open_tester
            # used to import it a second time, so anything the strategy does at
            # module level -- a print, a log, loading a model -- happened twice.
            self.fn = bt.load_strategy(self.strategy.text().strip())
            text = self.rules.toPlainText()
            # A strategy that carries a RULES string gets it used, so that the
            # size and the capital cannot be left at the defaults by forgetting
            # to type them: a 10 M account traded at "100% of 100,000" is a
            # whole backtest thrown away, and nothing on screen said so.  Only
            # while the box is untouched -- a rule the user typed is the answer.
            own = getattr(self.fn, "rules_text", "")
            if own.strip() and text.strip() == self.template().strip():
                self.rules.setPlainText(own)
                text = own
            rules, unknown = bt.parse_rules(text)
        except bt.StrategyError as exc:
            QtWidgets.QMessageBox.warning(self, "Cannot run this", str(exc))
            return
        if not text.strip() or text.strip() == self.template().strip():
            if QtWidgets.QMessageBox.question(
                    self, "No rule was changed",
                    "This run uses the defaults:\n\n"
                    f"    size      {rules['size']}\n"
                    f"    capital   {rules['capital']:,.2f}\n"
                    f"    spread    {rules['spread']}   "
                    "(a file with bid and ask uses its own)\n\n"
                    "A real account's size and capital belong here, or in a\n"
                    "RULES = \"\"\"...\"\"\" block in the strategy file.\n\n"
                    "Run on the defaults?") != QtWidgets.QMessageBox.Yes:
                return
        if unknown:
            keys = "\n".join(f"  {k}" for k in unknown[:8])
            if QtWidgets.QMessageBox.question(
                    self, "Unknown rules",
                    f"These lines are not rules and will be ignored:\n\n{keys}\n\nRun anyway?"
                    ) != QtWidgets.QMessageBox.Yes:
                return
        self.accept()

    def picked(self):
        i = self.market.currentIndex()
        feed = self.feeds[i]
        tf = TIMEFRAMES[self.tf.currentIndex()][1] if feed.kind == "tick" else feed.tf
        return (self.strategy.text().strip(), self.fn,
                self.rules.toPlainText(), feed, float(tf))


class TesterReport(QtWidgets.QDialog):
    """What the run did: the numbers, the equity curve, and the two downloads."""

    PLOT_POINTS = 4000     # a curve of 2 M points costs a frame and reads the same

    def __init__(self, parent, res, title):
        super().__init__(parent)
        self.res = res
        self.setWindowTitle(f"Tester -- {title}")

        head = QtWidgets.QLabel(
            f"{res.market}   {fmt_tf(res.tf)}   {res.bars:,} bars   "
            f"{len(res.trades):,} trades   "
            + ("forward test" if getattr(res, "live", False) else
               f"run in {res.seconds:.2f}s ({res.bars / max(res.seconds, 1e-9):,.0f} bars/s)"))
        head.setObjectName("symbol")

        grid = QtWidgets.QGridLayout()
        grid.setHorizontalSpacing(18)
        grid.setVerticalSpacing(3)
        mono = QtGui.QFont(MONO, 9)
        for row, (label, text) in enumerate(bt.report_rows(bt.metrics(res))):
            name = QtWidgets.QLabel(label)
            name.setObjectName("field")
            val = QtWidgets.QLabel(text)
            val.setFont(mono)
            val.setTextInteractionFlags(QtCore.Qt.TextSelectableByMouse)
            grid.addWidget(name, row, 0)
            grid.addWidget(val, row, 1)
        grid.setColumnStretch(1, 1)
        numbers = QtWidgets.QWidget()
        numbers.setLayout(grid)

        axis = TimeAxis(orientation="bottom")
        axis.ts, axis.i0 = res.ts, 0
        curve = Chart(axis)
        curve.follow = False
        style_plot(curve)
        step = max(1, res.ts.size // self.PLOT_POINTS)
        x = np.arange(0, res.ts.size, step, dtype="float64")
        curve.getPlotItem().plot(x, res.equity[::step],
                                 pen=pg.mkPen(ACCENT, width=1))
        curve.getPlotItem().addLine(y=float(res.rules["capital"]),
                                    pen=pg.mkPen(DIM, width=1, style=QtCore.Qt.DashLine))
        curve.getPlotItem().getViewBox().setMouseEnabled(True, True)
        curve.setMinimumHeight(220)

        split = QtWidgets.QHBoxLayout()
        split.addWidget(numbers)
        split.addWidget(curve, 1)

        buttons = QtWidgets.QDialogButtonBox(QtWidgets.QDialogButtonBox.Close)
        buttons.rejected.connect(self.reject)
        for text, slot in (("Save trade log...", self.save_trades),
                           ("Save equity curve...", self.save_equity)):
            b = buttons.addButton(text, QtWidgets.QDialogButtonBox.ActionRole)
            b.clicked.connect(slot)

        lay = QtWidgets.QVBoxLayout(self)
        lay.addWidget(head)
        if res.note:
            warn = QtWidgets.QLabel(res.note)
            warn.setWordWrap(True)
            warn.setStyleSheet(f"color:{ACCENT};")
            lay.addWidget(warn)
        if not res.trades:
            lay.addWidget(QtWidgets.QLabel(
                "No trades. The strategy never asked for a position, or every "
                "signal was refused by a rule."))
        lay.addLayout(split, 1)
        lay.addWidget(buttons)
        self.resize(1000, 480)

    def _save(self, what, suggest, rows):
        """Ask where it goes, then write it. The user picks the folder.

        `rows` is an iterator, not a string: building the whole CSV first cost
        7.42 s and 424 MB on a 3,700,000-bar curve, on this thread, with the
        window frozen for all of it.  Streaming the same file is 2.79 s and
        10 MB.
        """
        path, _ = QtWidgets.QFileDialog.getSaveFileName(
            self, f"Save {what}", os.path.join(os.path.expanduser("~"), suggest),
            "CSV (*.csv);;All files (*)")
        if not path:
            return
        try:
            with open(path, "w", newline="", encoding="utf-8") as fh:
                fh.writelines(rows)
        except OSError as exc:
            QtWidgets.QMessageBox.warning(self, f"Save {what}", str(exc))
            return
        owner = self.parent()
        if hasattr(owner, "stats"):
            owner._say(owner.stats, f"saved {os.path.basename(path)}")

    def save_trades(self):
        stem = re.sub(r"[^A-Za-z0-9_.-]", "_", self.res.market)
        self._save("trade log", f"{stem}_trades.csv", bt.trade_rows(self.res))

    def save_equity(self):
        stem = re.sub(r"[^A-Za-z0-9_.-]", "_", self.res.market)
        self._save("equity curve", f"{stem}_equity.csv", bt.equity_rows(self.res))


class MarketWindow(QtWidgets.QWidget):
    def __init__(self, feed: Feed, on_close):
        super().__init__()
        self.feed = feed
        self.on_close = on_close
        self._seen = -1
        self._dirty = True
        self._in_refresh = False
        self._yr = None
        self._mark_text = None
        mono = QtGui.QFont(MONO, 9)

        self.view = QtWidgets.QComboBox()
        if feed.kind == "tick":
            self.view.addItems(["Quotes", "Candles"])
            self.view.setCurrentIndex(0 if feed.has_quotes else 1)
        else:
            self.view.addItems(["Candles"])
            self.view.setEnabled(False)
        self.view.currentIndexChanged.connect(self._changed)

        self.tf = QtWidgets.QComboBox()
        self.tf.addItems([n for n, _ in TIMEFRAMES])
        self.tf.setCurrentIndex([s for _, s in TIMEFRAMES].index(60))
        self.tf.setEnabled(feed.kind == "tick")
        self.tf.currentIndexChanged.connect(self._retimeframe)

        self.follow = QtWidgets.QCheckBox("Follow")
        self.follow.setChecked(True)
        self.follow.toggled.connect(self._changed)

        self.ind_btn = QtWidgets.QPushButton("Indicators")
        self.ind_btn.setToolTip("Indicators on this chart only.")
        self.ind_btn.clicked.connect(self._edit_indicators)

        self.readout = QtWidgets.QLabel("")
        self.readout.setFont(mono)
        self.readout.setTextFormat(QtCore.Qt.RichText)

        title = QtWidgets.QLabel(feed.name)
        title.setObjectName("symbol")
        badge = QtWidgets.QLabel("TICK" if feed.kind == "tick" else "OHLC")
        badge.setObjectName("badge")

        def field(text):
            lab = QtWidgets.QLabel(text)
            lab.setObjectName("field")
            return lab

        bar = QtWidgets.QHBoxLayout()
        bar.setContentsMargins(0, 0, 0, 0)
        bar.setSpacing(8)
        bar.addWidget(title)
        bar.addWidget(badge)
        bar.addStretch(1)
        for w in (field("View"), self.view, field("TF"), self.tf, self.follow, self.ind_btn):
            bar.addWidget(w)
        rows = QtWidgets.QVBoxLayout()
        rows.setContentsMargins(11, 7, 11, 7)
        rows.setSpacing(5)
        rows.addLayout(bar)
        rows.addWidget(self.readout)
        head = QtWidgets.QFrame()
        head.setObjectName("head")
        head.setLayout(rows)

        self.axis = TimeAxis(orientation="bottom")
        self.chart = Chart(self.axis)
        pi = style_plot(self.chart)
        # With Follow off the drawn window is whatever the viewbox shows, so a
        # pan has to ask for the bars it moved on to.
        pi.getViewBox().sigRangeChanged.connect(self._range_changed)
        self.candles = CandleItem()
        pi.addItem(self.candles)
        self.curves = {
            "bid": pi.plot(pen=pg.mkPen(BID, width=1), stepMode="right"),
            "ask": pi.plot(pen=pg.mkPen(ASK, width=1), stepMode="right"),
            "last": pi.plot(pen=pg.mkPen(LAST, width=1, style=QtCore.Qt.DotLine)),
        }
        for c in self.curves.values():
            c.setDownsampling(auto=True, method="peak")
        # Where the tester's trades happened, drawn only as far as the replay
        # has got, so at any speed they arrive with the bars they happened on.
        self.trades = None          # the run's trades, or None
        self.trade_tf = 0.0         # the timeframe they were found on
        self._mk = {}
        self._mk_at = {}
        self._marks = {}
        for key, sym, colour, size in (("buy", "t1", ACCENT, 11), ("sell", "t", ACCENT, 11),
                                       ("win", "o", UP, 8), ("loss", "o", DOWN, 8)):
            it = pg.ScatterPlotItem(symbol=sym, size=size, pxMode=True,
                                    brush=pg.mkBrush(colour), pen=pg.mkPen(None))
            it.setZValue(20)
            pi.addItem(it)
            self._marks[key] = it

        self.mark = pg.InfiniteLine(angle=0, movable=False,
                                    pen=pg.mkPen(MARK, width=1, style=QtCore.Qt.DashLine),
                                    label="", labelOpts={"position": 0.015, "color": ON_ACCENT,
                                                         "fill": ACCENT, "movable": False,
                                                         "anchors": [(0, 0.5), (0, 0.5)]})
        pi.addItem(self.mark, ignoreBounds=True)

        # Oscillators cannot share the price axis -- RSI runs 0..100 against a
        # price in the thousands, so it would be a flat line on the floor.
        # They cannot share one pane with each other either: Hurst lives in
        # 0..1 and Drawdown in -10..0, and whichever has the smaller range
        # flattens onto the edge.  So one pane each, under the price, all
        # sharing its X range.
        #
        # shortcut: panes split the height evenly, so a dozen oscillators at
        # once leaves each a sliver; give them a scroll area if anyone does it.
        self.inds = []                      # [(indicator name, period)]
        self._ind_curves = {}               # label -> (curve, PlotItem)
        self._osc = {}                      # indicator name -> (Chart, PlotItem)
        self._ind_at, self._ind_key = 0.0, None

        lay = QtWidgets.QVBoxLayout(self)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(0)
        lay.addWidget(head)
        lay.addWidget(self.chart, 3)
        self._lay = lay
        self.setWindowTitle(os.path.basename(feed.path))

    # -- controls ------------------------------------------------------------
    def _changed(self, *_):
        self.chart.follow = self.follow.isChecked()
        self.chart.getPlotItem().getViewBox().setMouseEnabled(not self.chart.follow,
                                                              not self.chart.follow)
        self._dirty = True
        self._yr = None
        self.refresh(force=True)

    def _edit_indicators(self):
        picked = IndicatorDialog.pick(self, self.inds, f"Indicators -- {self.feed.name}")
        if picked is not None:
            self.set_indicators(picked)

    def set_indicators(self, specs):
        """Show exactly these (name, period) indicators. Rebuilds the curves."""
        self.inds = list(specs)
        # These are bar indicators: a period means n bars. Asking for one while
        # the tick view is showing would draw nothing at all, so move the view.
        if self.inds and self.view.currentText() == "Quotes" and self.view.isEnabled():
            self.view.setCurrentText("Candles")
        for curve, pane in self._ind_curves.values():
            pane.removeItem(curve)
        self._ind_curves = {}
        want = [n for n, _ in self.inds if ta.pane_of(n) == "osc"]
        for name in list(self._osc):
            if name not in want:
                chart, _ = self._osc.pop(name)
                self._lay.removeWidget(chart)
                chart.setParent(None)
                chart.deleteLater()
        for name in want:
            self._pane(name)
        self._label_bottom_axis()
        self._ind_key = None            # redraw now, do not wait for IND_HZ
        self._dirty = True
        self.refresh(force=True)

    def set_trades(self, res, open_pos=None):
        """Mark a tester run on this chart.  None clears the marks.

        `open_pos` is (entry bar, entry price, long?) for a forward test that
        is in a trade right now: its entry shows before it has an exit.
        """
        done = res.trades if res is not None and res.trades else []
        self.trades = done or None
        self.trade_tf = float(res.tf) if res is not None else 0.0
        self._mk = {}
        if done or open_pos:
            ins = [(t["entry_i"], t["entry"], t["side"] == "long") for t in done]
            if open_pos:
                ins.append((int(open_pos[0]), float(open_pos[1]), bool(open_pos[2])))
            # one array each, built once, so a frame only slices them
            self._mk = {
                "in_i": np.array([a for a, _, _ in ins], dtype="int64"),
                "in_px": np.array([b for _, b, _ in ins], dtype="float64"),
                "long": np.array([c for _, _, c in ins], dtype=bool),
                "out_i": np.array([t["exit_i"] for t in done], dtype="int64"),
                "out_px": np.array([t["exit"] for t in done], dtype="float64"),
                "won": np.array([t["pnl"] > 0 for t in done], dtype=bool),
            }
            self._mk["short"] = ~self._mk["long"]
            self._mk["lost"] = ~self._mk["won"]
        self._mk_at = {}
        self._dirty = True
        self.refresh(force=True)

    def _draw_trades(self, lo, hi):
        """The entries and exits inside the drawn window, and nothing else."""
        on = (self._mk and self.view.currentText() != "Quotes"
              and abs(self.feed.tf - self.trade_tf) < 1e-9)
        if not on:
            if self._mk_at:
                for it in self._marks.values():
                    it.setData([], [])
                self._mk_at = {}
            return
        m = self._mk
        # Two measurements shaped this.  Trades come out in time order, so both
        # index arrays rise and the drawn window is a slice: searchsorted costs
        # 0.001 ms against 0.034 ms for a mask over all 45,000 of them.  But
        # the real cost was setData, 0.087 ms an item and 0.32 ms a frame for
        # the four, redrawing marks that had not moved.  Each item now redraws
        # only when its own slice changes.  Measured on 90,000 bars:
        #
        #                              window still   window moving a bar a frame
        #   2,047 trades (an SMA cross)    0.007 ms              0.016 ms
        #   44,999 trades (one per 2 bars) 0.009 ms              0.166 ms
        #
        # against a 6.94 ms frame on a 144 Hz screen.  In the replay, where the
        # window advances on its own, the marks cost +0.02 ms a frame at 100x
        # and only show up at 1 day/s (+1.73 ms), where every slice changes
        # every frame and the chart alone already costs 7.6 ms.
        for key, idx, px, pick in (("buy", m["in_i"], m["in_px"], m["long"]),
                                   ("sell", m["in_i"], m["in_px"], m["short"]),
                                   ("win", m["out_i"], m["out_px"], m["won"]),
                                   ("loss", m["out_i"], m["out_px"], m["lost"])):
            lof, hif = np.searchsorted(idx, (lo, hi))
            at = (int(lof), int(hif))
            if self._mk_at.get(key) == at:
                continue
            self._mk_at[key] = at
            if lof == hif:
                self._marks[key].setData([], [])
                continue
            keep = pick[lof:hif]
            self._marks[key].setData(idx[lof:hif][keep].astype("float64"),
                                     px[lof:hif][keep])

    def _pane(self, name):
        """The oscillator pane for one indicator, made the first time it shows."""
        hit = self._osc.get(name)
        if hit is None:
            chart = Chart(TimeAxis(orientation="bottom"))
            pi = style_plot(chart)
            # Four unlabelled panes of squiggles are four riddles, so name the
            # line inside its own pane.  Lives and dies with the pane, so
            # nothing has to tidy entries up when indicators change.
            pi.addLegend(offset=(6, 2), labelTextSize="7pt", labelTextColor=DIM,
                         brush=pg.mkBrush(0, 0, 0, 0), pen=None)
            pi.getAxis("left").setWidth(self.chart.getPlotItem().getAxis("left").width())
            chart.setXLink(self.chart)
            chart.setMouseEnabled(False, False)      # the price chart drives X
            self._lay.addWidget(chart, 1)
            self._osc[name] = hit = (chart, pi)
        return hit

    def _label_bottom_axis(self):
        """Only the lowest pane carries times; the rest would repeat them."""
        charts = [self.chart] + [c for _, (c, _) in
                                 sorted(self._osc.items(), key=self._pane_order)]
        for c in charts:
            c.getPlotItem().getAxis("bottom").setStyle(showValues=c is charts[-1])

    def _pane_order(self, item):
        """Panes stack in the order the indicators were chosen."""
        names = [n for n, _ in self.inds]
        return names.index(item[0]) if item[0] in names else len(names)

    def _curve(self, label, name):
        """The curve for one indicator line, made the first time it is drawn."""
        hit = self._ind_curves.get(label)
        if hit is None:
            pane = (self._pane(name)[1] if ta.pane_of(name) == "osc"
                    else self.chart.getPlotItem())
            colour = INDC[len(self._ind_curves) % len(INDC)]
            curve = pane.plot(pen=pg.mkPen(colour, width=1),
                              name=label if pane is not self.chart.getPlotItem() else None)
            curve.setDownsampling(auto=True, method="peak")
            self._ind_curves[label] = hit = (curve, pane)
        return hit[0]

    def _warmup(self):
        """Extra bars before the drawn window that the indicators need."""
        return max((ta.WARMUP(n) for _, n in self.inds), default=0)

    def _window(self, total, n_show):
        """(first, last) index to draw, as a half-open range.

        Following the tape means the newest n_show.  With Follow off the user
        pans and zooms freely, and the chart used to hand pyqtgraph every bar
        in the file and let the viewbox clip -- fine at 90k bars, hopeless at
        the 10M a 1 TB tick file makes.  Read the range off the viewbox
        instead and draw only that, with a bar either side so a partly visible
        candle at the edge is still there.
        """
        if self.chart.follow:
            return max(0, total - n_show), total
        (x0, x1), _ = self.chart.getPlotItem().getViewBox().viewRange()
        lo = max(0, min(total, int(np.floor(x0)) - 1))
        return lo, max(lo, min(total, int(np.ceil(x1)) + 2))

    def _range_changed(self, *_):
        """Panning with Follow off changes which bars are wanted, so redraw.

        Only needed because the window is no longer the whole file; while it
        was, pyqtgraph could re-render what it already had.  refresh() leaves
        the viewbox alone with Follow off, so this cannot feed itself.
        """
        if self.chart.follow or self._in_refresh:
            return
        self._dirty = True
        self.refresh()

    def _draw_indicators(self, bars, lo, total, x, w0=0):
        if not self.inds or total == 0:
            for curve, _ in self._ind_curves.values():
                curve.setData(np.empty(0), np.empty(0))
            self._ind_key = None
            return

        # Indicators are the dearest thing on the chart: measured on this
        # machine, seven of them cost 2.8 ms a frame and all twenty cost 10.6,
        # against a 6.9 ms budget on a 144 Hz screen.  They also barely move
        # frames, so recompute them at IND_HZ instead.
        # Skipping is only safe while the bar window is unchanged -- then x is
        # identical too, and the curves still line up with the candles.  A new
        # bar changes the key and forces the work immediately.
        now = time.monotonic()
        key = (lo, total, self.feed.tf, len(self.inds))
        if key == self._ind_key and now - self._ind_at < 1.0 / IND_HZ:
            return
        self._ind_at, self._ind_key = now, key

        drawn = set()
        for name, n in self.inds:
            # Feed the indicator only what is on screen plus its run-up, so the
            # cost follows the window and not the size of the file.
            # w0 is the smallest w over every active indicator, so w >= w0
            # and the window always holds this indicator's run-up.
            w = max(w0, lo - ta.WARMUP(n))
            sub = {k: np.asarray(bars[k][w - w0:total - w0], dtype="float64")
                   if k in bars else np.zeros(total - w)
                   for k in ("open", "high", "low", "close", "vol")}
            for label, series in ta.compute(name, sub, n).items():
                self._curve(label, name).setData(x, series[lo - w:])
                drawn.add(label)
        for label, (curve, _) in self._ind_curves.items():
            if label not in drawn:
                curve.setData(np.empty(0), np.empty(0))

    def _retimeframe(self, *_):
        self.feed.set_tf(TIMEFRAMES[self.tf.currentIndex()][1])
        self.refresh(force=True)

    def closeEvent(self, ev):
        self.on_close(self)
        super().closeEvent(ev)

    # -- painting ------------------------------------------------------------
    def refresh(self, force=False):
        f = self.feed
        if not force and f.count == self._seen and not self._dirty:
            return
        self._seen, self._dirty = f.count, False
        self._in_refresh = True
        try:
            self._refresh()
        finally:
            self._in_refresh = False

    def _refresh(self):
        f = self.feed
        quotes = f.kind == "tick" and self.view.currentText() == "Quotes"
        n_show = self.chart.view_bars

        if quotes:
            t = f.ticks
            lo, hi = self._window(t.n, n_show)
            x = np.arange(lo, hi, dtype="float64")
            self.axis.ts, self.axis.i0 = t.view("ts"), 0
            self.candles.set_data(np.empty(0), *[np.empty(0)] * 4)
            cut = lambda key: t.view(key, lo)[: hi - lo]
            for key in ("bid", "ask"):
                self.curves[key].setData(x, cut(key))
            last = cut("close")
            self.curves["last"].setData(x, last if np.isfinite(last).any() else np.full(x.size, np.nan))
            hi_src = [cut("bid"), cut("ask"), last]
            total = t.n
            self._draw_indicators({}, lo, 0, x)   # indicators need bars, not quotes
            self._draw_trades(0, 0)               # trades are on bars too
        else:
            total = f.bar_count
            lo, hi = self._window(total, n_show)
            # Only the drawn bars and whatever run-up the indicators need.
            # Asking for the whole history copied six columns a frame.
            w0 = max(0, lo - self._warmup())
            b = f.bar_view(w0)
            hi = min(hi, w0 + b["ts"].size)
            x = np.arange(lo, hi, dtype="float64")
            self.axis.ts, self.axis.i0 = b["ts"], w0
            for c in self.curves.values():
                c.setData(np.empty(0), np.empty(0))
            o, h, l, cl = (b[k][lo - w0:hi - w0] for k in ("open", "high", "low", "close"))
            cols = max(60, self.chart.viewport().width() // 3)    # >=3 px a candle
            self.candles.set_data(*bin_bars(x, o, h, l, cl, cols))
            hi_src = [h, l]
            for chart, _ in self._osc.values():
                ax = chart.getPlotItem().getAxis("bottom")
                ax.ts, ax.i0 = b["ts"], w0
            self._draw_indicators(b, lo, hi, x, w0)
            self._draw_trades(lo, hi)

        if self.chart.follow and x.size:
            vb = self.chart.getPlotItem().getViewBox()
            vals = np.concatenate([v for v in hi_src if v.size])
            vals = vals[np.isfinite(vals)]
            if vals.size:
                top, bot = float(vals.max()), float(vals.min())
                pad = (top - bot) * 0.08 or max(abs(top) * 1e-4, 1e-9)
                lo_y, hi_y = bot - pad, top + pad
                cur = self._yr
                # hysteresis: only rescale when price leaves the band or the band is
                # twice as tall as it needs to be -- a Y range that moves every frame
                # makes pyqtgraph rebuild the price axis and grid every frame.
                if (cur is None or lo_y < cur[0] or hi_y > cur[1]
                        or (hi_y - lo_y) * 2 < cur[1] - cur[0]):
                    self._yr = (lo_y - pad, hi_y + pad)
            # span a fixed n_show bars even before that many exist, or the first
            # few candles are stretched across the whole window
            left = total - n_show
            vb.setRange(xRange=(left, total + max(1.0, n_show * 0.02)),
                        yRange=self._yr, padding=0)

        px = f.last.get("price", np.nan) if f.last else np.nan
        digits = digits_for(px)
        if np.isfinite(px):
            self.mark.setPos(px)
            text = f"{px:,.{digits}f}"
            if text != self._mark_text:
                self._mark_text = text
                self.mark.label.setText(text)
            self.mark.setVisible(True)
        else:
            self.mark.setVisible(False)
        self.readout.setText(self._text(digits, total))


    def _text(self, digits, shown):
        f, L = self.feed, self.feed.last or {}
        cell = lambda name, val, colour=FG: (
            f"<span style='color:{DIM}'>{name}</span> "
            f"<span style='color:{colour}'>{val}</span>")
        parts = []
        if f.kind == "tick":
            bid, ask = L.get("bid", np.nan), L.get("ask", np.nan)
            spread = ask - bid if np.isfinite(bid) and np.isfinite(ask) else np.nan
            parts += [cell("BID", fmt_px(bid, digits), BID), cell("ASK", fmt_px(ask, digits), ASK),
                      cell("SPR", fmt_px(spread, digits))]
        else:
            parts += [cell("O", fmt_px(L.get("open"), digits)), cell("H", fmt_px(L.get("high"), digits)),
                      cell("L", fmt_px(L.get("low"), digits))]
        if f.kind != "tick":
            vol = L.get("vol", np.nan)
            parts.append(cell("V", f"{vol:,.0f}" if np.isfinite(vol) else "--"))
        parts += [cell("LAST", fmt_px(L.get("price"), digits), ACCENT),
                  cell("", fmt_time(L.get("ts"), f.kind == "tick")[5:] if f.kind == "tick"
                       else fmt_time(L.get("ts"), False)[:16], DIM),
                  cell("TICKS" if f.kind == "tick" and self.view.currentText() == "Quotes" else "BARS",
                       f"{shown:,}")]
        if f.eof and not f._pending():
            parts.append(f"<span style='color:{DOWN}'>END</span>")
        return " &nbsp; ".join(parts)


GL_LINES, GL_FLOAT, GL_COLOR_BUFFER_BIT = 0x0001, 0x1406, 0x4000
WALL_VERT = """#version 330 core
layout(location = 0) in vec2 pos;
uniform vec2 vp;
void main() { gl_Position = vec4(pos.x / vp.x * 2.0 - 1.0,
                                 1.0 - pos.y / vp.y * 2.0, 0.0, 1.0); }"""
WALL_FRAG = """#version 330 core
uniform vec4 col;
out vec4 frag;
void main() { frag = col; }"""


def _rgba(name):
    c = QtGui.QColor(name)
    return c.redF(), c.greenF(), c.blueF(), 1.0


class WallMixin:
    """Grid layout for every loaded market, shared by the two wall renderers.

    One widget draws every market.  500 chart windows takes 2.5 minutes to open
    and redraws each chart about once a minute: Qt costs more per window than
    the data costs per market, so the whole wall is laid out as one matrix and
    drawn as two polyline batches -- one for markets up, one for down.
    """

    def _init_wall(self, feeds):
        self.feeds = feeds                 # callable -> list of Feed
        self.cells = []                    # (rect, feed), rebuilt when the grid moves
        self._geom_key = self._geom = None
        self._buf = self._xs = self._ys = None
        self._pending = False

    def ask(self):
        """Request a repaint, but never queue one on top of a paint still due.

        On a fast screen an update() every frame can out-run the paint it
        asked for,
        and Qt then serves timers ahead of the paint queue until nothing is
        drawn at all -- measured: 0 repaints a second.
        """
        if not self._pending:
            self._pending = True
            self.update()

    def mouseDoubleClickEvent(self, ev):
        for rect, feed in self.cells:
            if rect.contains(ev.position().toPoint()):
                self.picked.emit(feed)
                return

    def _grid(self, n, W, H):
        """Cell rectangles. Recomputed only when the window or the count changes."""
        if self._geom_key == (n, W, H):
            return self._geom
        cols = max(1, int(round((n * W / max(1, H)) ** 0.5)))
        rows = max(1, -(-n // cols))
        cw, ch = W / cols, H / rows
        self.cells = [(QtCore.QRect(int(k % cols * cw), int(k // cols * ch),
                                    int(cw), int(ch)), None) for k in range(n)]
        self._geom_key, self._geom = (n, W, H), (cols, rows, cw, ch)
        return self._geom

    def _layout(self, feeds, W, H):
        """Scale every market's closes into its own cell.

        One (n, want) matrix instead of n little arrays: the whole wall is
        placed in a handful of numpy calls rather than one trip through the
        interpreter per market.  X and Y are views into buffers that carry a
        spare NaN column at the end, which is what separates one cell's
        polyline from the next when QPainter draws them in one path.
        """
        n = len(feeds)
        cols, rows, cw, ch = self._grid(n, W, H)
        pad = 3.0
        want = max(8, int(cw - 2 * pad))
        # 1000 text draws is most of the cost of a 500-cell wall, and 7pt in a
        # 77px cell is unreadable anyway: label only when the cells are big
        label = cw >= 96 and ch >= 48
        if self._buf is None or self._buf.shape != (n, want + 1):
            self._buf = np.empty((n, want + 1))
            self._xs = np.empty((n, want + 1))
            self._ys = np.empty((n, want + 1))
        M, XS, YS = self._buf, self._xs, self._ys
        M[:, -1] = XS[:, -1] = YS[:, -1] = np.nan
        body = M[:, :want]
        body[:] = np.nan
        for k, f in enumerate(feeds):
            y = f.bars.view("close")
            if y.size:
                body[k, max(0, want - y.size):] = y[-want:]   # newest at the right
        lo = np.nanmin(body, axis=1)
        hi = np.nanmax(body, axis=1)
        span = np.where(hi > lo, hi - lo, 1.0)
        cy = ((np.arange(n) // cols) * ch)[:, None]
        height = max(2.0, ch - 2 * pad - (12.0 if label else 0.0))
        YS[:, :want] = (cy + ch - pad) - (body - lo[:, None]) / span[:, None] * height
        XS[:, :want] = ((np.arange(n) % cols) * cw + pad)[:, None] \
            + np.linspace(0.0, cw - 2 * pad, want)[None, :]
        if self.cells and self.cells[0][1] is not feeds[0]:
            self.cells = [(r, f) for (r, _), f in zip(self.cells, feeds)]
        has = np.isfinite(body).any(axis=1)
        first = body[np.arange(n), np.argmax(np.isfinite(body), axis=1)]
        # up or down over the window: first drawn point against the last
        up = np.nan_to_num(body[:, -1] - first, nan=0.0) >= 0
        return cols, rows, cw, ch, want, label, up, has

    def _labels(self, p, label):
        if not label:
            return
        font = p.font()
        font.setPointSizeF(7.5)
        p.setFont(font)
        for rect, f in self.cells:
            if f is None:
                continue
            chg = f.day_change()
            p.setPen(QtGui.QColor(FG))
            p.drawText(rect.adjusted(4, 2, -4, 0),
                       QtCore.Qt.AlignLeft | QtCore.Qt.AlignTop, f.name[:11])
            if np.isfinite(chg):
                p.setPen(QtGui.QColor(UP if chg >= 0 else DOWN))
                p.drawText(rect.adjusted(4, 2, -4, 0),
                           QtCore.Qt.AlignRight | QtCore.Qt.AlignTop, f"{chg:+.1f}")

    def _draw_raster(self, p):
        """QPainter version: two paths, NaN-separated. The fallback, and the
        reference the GPU version is checked against."""
        feeds = self.feeds()
        n = len(feeds)
        W, H = self.width(), self.height()
        p.fillRect(0, 0, W, H, QtGui.QColor(CANVAS))
        if not n:
            p.setPen(QtGui.QColor(DIM))
            p.drawText(QtCore.QRect(0, 0, W, H), QtCore.Qt.AlignCenter,
                       "no data loaded  -  Ctrl+O")
            return
        cols, rows, cw, ch, want, label, up, has = self._layout(feeds, W, H)
        for mask, colour in ((up & has, UP), (~up & has, DOWN)):
            if not mask.any():
                continue
            pen = QtGui.QPen(QtGui.QColor(colour))
            pen.setCosmetic(True)
            p.setPen(pen)
            p.drawPath(pg.functions.arrayToQPath(self._xs[mask].ravel(),
                                                 self._ys[mask].ravel(),
                                                 connect="finite"))
        p.setPen(QtGui.QColor(GRID))
        for c in range(1, cols):
            p.drawLine(QtCore.QPointF(c * cw, 0), QtCore.QPointF(c * cw, H))
        for r in range(1, rows):
            p.drawLine(QtCore.QPointF(0, r * ch), QtCore.QPointF(W, r * ch))
        self._labels(p, label)


class WallView(WallMixin, QtWidgets.QWidget):
    """The CPU wall: every market as a sparkline, drawn by QPainter."""

    picked = QtCore.Signal(object)
    backend = "CPU"

    def __init__(self, feeds):
        super().__init__()
        self._init_wall(feeds)
        self.setAutoFillBackground(True)
        pal = self.palette()
        pal.setColor(QtGui.QPalette.Window, QtGui.QColor(CANVAS))
        self.setPalette(pal)

    def paintEvent(self, _ev):
        self._pending = False
        self._draw_raster(QtGui.QPainter(self))


class GLWall(WallMixin, QtOpenGL.QOpenGLWindow):
    """The GPU wall: the same layout, uploaded once a frame and drawn as lines.

    QPainter spends ~2.7 ms rasterising 23k line segments and another ~2 ms
    blitting a 1600x900 backing store; the same segments through one vertex
    buffer cost 0.2 ms and no blit.

    This is a QOpenGLWindow in a window container, not a QOpenGLWidget: a
    QOpenGLWidget renders to an FBO that Qt then composites into the parent's
    backing store, and that composite is the whole cost.  Measured with the
    same 23k segments inside the same main window: QOpenGLWidget 85 paints/s,
    QOpenGLWindow 466.
    """

    picked = QtCore.Signal(object)
    backend = "GPU"

    def __init__(self, feeds):
        super().__init__()
        self._init_wall(feeds)
        self._ok = False
        self._prog = self._vbo = self._vao = None
        self._verts = None
        fmt = QtGui.QSurfaceFormat()
        fmt.setVersion(3, 3)
        fmt.setProfile(QtGui.QSurfaceFormat.CoreProfile)
        fmt.setSwapInterval(0)      # else the wall is pinned to the monitor's rate
        self.setFormat(fmt)

    def initializeGL(self):
        try:
            prog = QtOpenGL.QOpenGLShaderProgram(self)
            ok = prog.addShaderFromSourceCode(QtOpenGL.QOpenGLShader.Vertex, WALL_VERT)
            ok &= prog.addShaderFromSourceCode(QtOpenGL.QOpenGLShader.Fragment, WALL_FRAG)
            ok &= prog.link()
            if not ok:
                raise RuntimeError(prog.log())
            self._vao = QtOpenGL.QOpenGLVertexArrayObject(self)
            self._vao.create()
            self._vbo = QtOpenGL.QOpenGLBuffer(QtOpenGL.QOpenGLBuffer.VertexBuffer)
            self._vbo.create()
            self._vbo.setUsagePattern(QtOpenGL.QOpenGLBuffer.StreamDraw)
            self._prog, self._ok = prog, True
        except Exception as exc:            # no GL, no 3.3, driver trouble
            self.backend = f"CPU (no GL: {exc})"
            self._ok = False

    def _segments(self, want, rows_mask):
        """(m, want) polylines -> a flat GL_LINES vertex array."""
        x = self._xs[rows_mask, :want]
        y = self._ys[rows_mask, :want]
        if x.shape[0] == 0 or want < 2:
            return None
        # a market with fewer bars than the cell is wide has leading NaNs:
        # pin them to its first real point so they draw as zero-length segments
        firsty = y[np.arange(y.shape[0]), np.argmax(np.isfinite(y), axis=1)]
        y = np.where(np.isfinite(y), y, firsty[:, None])
        out = np.empty((x.shape[0], want - 1, 2, 2), dtype=np.float32)
        out[:, :, 0, 0] = x[:, :-1]
        out[:, :, 0, 1] = y[:, :-1]
        out[:, :, 1, 0] = x[:, 1:]
        out[:, :, 1, 1] = y[:, 1:]
        return out.reshape(-1, 2)

    def _grid_lines(self, cols, rows, cw, ch, W, H):
        v = np.empty((cols - 1 + rows - 1, 2, 2), dtype=np.float32)
        c = np.arange(1, cols) * cw
        r = np.arange(1, rows) * ch
        v[:cols - 1, 0, 0] = v[:cols - 1, 1, 0] = c
        v[:cols - 1, 0, 1], v[:cols - 1, 1, 1] = 0.0, H
        v[cols - 1:, 0, 1] = v[cols - 1:, 1, 1] = r
        v[cols - 1:, 0, 0], v[cols - 1:, 1, 0] = 0.0, W
        return v.reshape(-1, 2)

    def paintGL(self):
        self._pending = False
        if not self._ok:
            self._draw_raster(QtGui.QPainter(self))
            return
        feeds = self.feeds()
        W, H = self.width(), self.height()
        f = QtGui.QOpenGLContext.currentContext().functions()
        f.glClearColor(*_rgba(CANVAS))
        f.glClear(GL_COLOR_BUFFER_BIT)
        if not feeds:
            p = QtGui.QPainter(self)
            p.setPen(QtGui.QColor(DIM))
            p.drawText(QtCore.QRect(0, 0, W, H), QtCore.Qt.AlignCenter,
                       "no data loaded  -  Ctrl+O")
            return
        cols, rows, cw, ch, want, label, up, has = self._layout(feeds, W, H)
        batches, parts = [], []
        for mask, colour in ((up & has, UP), (~up & has, DOWN)):
            seg = self._segments(want, mask) if mask.any() else None
            if seg is not None:
                parts.append(seg)
                batches.append((seg.shape[0], colour))
        grid = self._grid_lines(cols, rows, cw, ch, W, H)
        if grid.size:
            parts.append(grid)
            batches.append((grid.shape[0], GRID))
        if not parts:
            return
        verts = np.concatenate(parts) if len(parts) > 1 else parts[0]
        self._prog.bind()
        self._vao.bind()
        self._vbo.bind()
        raw = verts.tobytes()
        self._vbo.allocate(raw, len(raw))
        self._prog.enableAttributeArray(0)
        self._prog.setAttributeBuffer(0, GL_FLOAT, 0, 2, 0)
        self._prog.setUniformValue("vp", float(W), float(H))
        at = 0
        for count, colour in batches:
            self._prog.setUniformValue("col", *_rgba(colour))
            f.glDrawArrays(GL_LINES, at, count)
            at += count
        self._vbo.release()
        self._vao.release()
        self._prog.release()
        if label:
            self._labels(QtGui.QPainter(self), label)


def gl_usable():
    """True if an OpenGL 3.3 core context can really be created and made current.

    GLWall already degrades to its raster path when initializeGL fails, and
    make_wall already catches a constructor that raises.  Neither helps when
    the platform has no GL at all: QOpenGLWindow then dies inside Qt at its
    first paint, and a segfault is not an exception, so no try/except above it
    can catch it.  The window went away on the first press of Wall.

    So ask before building one.  Measured in a container with no EGL: this
    returns False, the QPainter wall is used, and the whole UI self-check
    passes where the process used to die.
    """
    try:
        fmt = QtGui.QSurfaceFormat()
        fmt.setVersion(3, 3)
        fmt.setProfile(QtGui.QSurfaceFormat.CoreProfile)
        surface = QtGui.QOffscreenSurface()
        surface.setFormat(fmt)
        surface.create()
        if not surface.isValid():
            return False
        ctx = QtGui.QOpenGLContext()
        ctx.setFormat(fmt)
        if not ctx.create():
            return False
        if not ctx.makeCurrent(surface):
            return False
        ctx.doneCurrent()
        return True
    except Exception:
        return False


def make_wall(feeds):
    """-> (renderer, widget to put in the layout).

    The GPU wall is a QOpenGLWindow, so it needs a container widget; the
    QPainter wall is its own widget.  --cpu-wall forces the second, and so
    does a platform where gl_usable() says a context cannot be had.
    """
    if "--cpu-wall" not in sys.argv and gl_usable():
        try:
            gl = GLWall(feeds)
            host = QtWidgets.QWidget.createWindowContainer(gl)
            host.setFocusPolicy(QtCore.Qt.StrongFocus)
            return gl, host
        except Exception:
            pass
    w = WallView(feeds)
    return w, w


class WatchModel(QtCore.QAbstractTableModel):
    """Every loaded market as one row.

    500 charts cannot be drawn; 500 rows can.  The table asks for the cells it
    can see and nothing else, so cost follows the viewport, not the symbol count.
    """

    HEAD = ("Symbol", "Kind", "Last", "Chg %", "Bid", "Ask")

    def __init__(self):
        super().__init__()
        self.feeds = []
        self._chg = {}            # id(feed) -> (bar count, day change)

    def add(self, feeds):
        if not feeds:
            return
        n = len(self.feeds)
        self.beginInsertRows(QtCore.QModelIndex(), n, n + len(feeds) - 1)
        self.feeds.extend(feeds)
        self.endInsertRows()

    def clear(self):
        self.beginResetModel()
        self.feeds = []
        self._chg.clear()
        self.endResetModel()

    def rowCount(self, parent=QtCore.QModelIndex()):
        return 0 if parent.isValid() else len(self.feeds)

    def columnCount(self, parent=QtCore.QModelIndex()):
        return len(self.HEAD)

    def headerData(self, i, orient, role=QtCore.Qt.DisplayRole):
        if role == QtCore.Qt.DisplayRole and orient == QtCore.Qt.Horizontal:
            return self.HEAD[i]
        return None

    def change(self, f):
        seen = self._chg.get(id(f))
        if seen is None or seen[0] != f.count:
            seen = (f.count, f.day_change())
            self._chg[id(f)] = seen
        return seen[1]

    def data(self, index, role=QtCore.Qt.DisplayRole):
        f = self.feeds[index.row()]
        col, L = index.column(), (f.last or {})
        px = L.get("price", np.nan)
        if role == QtCore.Qt.DisplayRole:
            d = digits_for(px)
            if col == 0:
                return f.name
            if col == 1:
                return "TICK" if f.kind == "tick" else "OHLC"
            if col == 2:
                return fmt_px(px, d)
            if col == 3:
                c = self.change(f)
                return "--" if not np.isfinite(c) else f"{c:+.2f}"
            if col == 4:
                return fmt_px(L.get("bid", np.nan), d)
            return fmt_px(L.get("ask", np.nan), d)
        if role == QtCore.Qt.ForegroundRole and col == 3:
            c = self.change(f)
            if np.isfinite(c) and c:
                return QtGui.QBrush(QtGui.QColor(UP if c > 0 else DOWN))
        if role == QtCore.Qt.TextAlignmentRole and col >= 2:
            return int(QtCore.Qt.AlignRight | QtCore.Qt.AlignVCenter)
        return None

    def tick(self, first=0, last=None):
        """Repaint the live columns of the rows the user can actually see.

        Telling the view that all 499 rows changed makes it walk all 499; with
        a 40-row viewport that was a ~20 ms hitch ten times a second."""
        if not self.feeds:
            return
        last = len(self.feeds) - 1 if last is None else min(last, len(self.feeds) - 1)
        if last < first:
            return
        self.dataChanged.emit(self.index(first, 2), self.index(last, 5),
                              [QtCore.Qt.DisplayRole, QtCore.Qt.ForegroundRole])


# ------------------------------------------------------------------ main window

class MainWindow(QtWidgets.QMainWindow):
    def __init__(self, paths=()):
        super().__init__()
        self.setWindowTitle(f"Market Replay {__version__}")
        self.resize(1480, 900)
        # One rate for the timer, the clock and the frame budget.  Rounding to
        # whole milliseconds is what the Qt timer takes, so take the rounded
        # rate back rather than budgeting against one the timer cannot keep.
        self.interval = max(1, int(round(1000.0 / (FPS or screen_fps()))))
        self.fps = 1000.0 / self.interval
        self.clock = Clock(fps=self.fps)
        self.windows: list[MarketWindow] = []
        self.indicators = []        # applied to every chart, and to new ones
        self.playing = False
        self._eps = 0.0
        self._last_frame = time.perf_counter()
        self._cursor = 0
        self._per_frame = 1
        self._ontime = 0
        self._events = 5_000          # events a frame may move; adapts to the machine
        self._step = 0.0              # last frame's data-step time

        self._pool = None
        self._futures = []
        self._restore = None        # workspace waiting for its files to load
        # path -> rows converted so far, written by the loader threads.  A dict
        # assignment of one key is atomic under the GIL and the status bar is
        # the only reader, so this needs no lock.
        self._converting = {}
        self._test = None          # (future, feed, tf) while a tester run is on
        self._test_at = (0, 0)     # bars done, bars total
        self._test_stop = False
        self._live = None          # a forward test in progress, see _start_live
        self._failed = []
        self._auto_chart = True
        self._watch_due = 0.0
        self._said = {}

        self.mdi = QtWidgets.QMdiArea()
        self.mdi.setViewMode(QtWidgets.QMdiArea.SubWindowView)
        self.mdi.setBackground(QtGui.QColor(CANVAS))
        self.wall, self.wall_host = make_wall(lambda: self.wmodel.feeds)
        self.wall.picked.connect(self._pick_from_wall)
        self.stack = QtWidgets.QStackedWidget()
        self.stack.addWidget(self.mdi)
        self.stack.addWidget(self.wall_host)
        self.setCentralWidget(self.stack)

        self._build_watch()
        self._build_toolbar()
        self._build_status()

        self.loader = QtCore.QTimer(self)
        self.loader.timeout.connect(self._drain)
        self._to_chart = []
        self.charter = QtCore.QTimer(self)
        self.charter.timeout.connect(self._chart_some)
        self.testing = QtCore.QTimer(self)
        self.testing.timeout.connect(self._drain_test)
        self.setStyleSheet(STYLE)

        self.timer = QtCore.QTimer(self)
        self.timer.setTimerType(QtCore.Qt.PreciseTimer)
        self.timer.timeout.connect(self._frame)
        self.timer.start(self.interval)

        if paths:
            self.load(list(paths))

    # -- chrome --------------------------------------------------------------
    def _build_watch(self):
        self.wmodel = WatchModel()
        self.watch = QtWidgets.QTableView()
        self.watch.setModel(self.wmodel)
        self.watch.setFont(QtGui.QFont(MONO, 9))
        self.watch.setSelectionBehavior(QtWidgets.QAbstractItemView.SelectRows)
        self.watch.setSelectionMode(QtWidgets.QAbstractItemView.SingleSelection)
        self.watch.setEditTriggers(QtWidgets.QAbstractItemView.NoEditTriggers)
        self.watch.setShowGrid(False)
        self.watch.setAlternatingRowColors(True)
        self.watch.setWordWrap(False)
        self.watch.doubleClicked.connect(
            lambda ix: self.open_chart(self.wmodel.feeds[ix.row()]))
        vh = self.watch.verticalHeader()
        vh.setVisible(False)
        vh.setSectionResizeMode(QtWidgets.QHeaderView.Fixed)   # uniform rows = fast scroll
        vh.setDefaultSectionSize(19)
        hh = self.watch.horizontalHeader()
        # Interactive, not ResizeToContents: that mode re-measures every row of the
        # model on every data change, which is a full 500-symbol scan 5 times a second.
        hh.setSectionResizeMode(QtWidgets.QHeaderView.Interactive)
        hh.setStretchLastSection(True)
        hh.setHighlightSections(False)
        for i, wpx in enumerate((132, 46, 84, 68, 80, 80)):
            self.watch.setColumnWidth(i, wpx)
        self.dock = QtWidgets.QDockWidget("Market Watch", self)
        self.dock.setObjectName("watch")
        self.dock.setWidget(self.watch)
        self.dock.setFeatures(QtWidgets.QDockWidget.DockWidgetMovable
                              | QtWidgets.QDockWidget.DockWidgetClosable)
        self.addDockWidget(QtCore.Qt.LeftDockWidgetArea, self.dock)
        self.dock.setMinimumWidth(300)
        self.resizeDocks([self.dock], [496], QtCore.Qt.Horizontal)

    def _build_toolbar(self):
        tb = self.addToolBar("main")
        tb.setMovable(False)
        tb.setIconSize(QtCore.QSize(16, 16))

        def act(text, slot, shortcut=None, tip=""):
            a = QtGui.QAction(text, self)
            a.triggered.connect(slot)
            if shortcut:
                a.setShortcut(shortcut)
            a.setToolTip(tip or text)
            tb.addAction(a)
            return a

        act("Open Data...", self.pick_files, "Ctrl+O", "Add one or more data files (works while running)")
        act("Open Workspace...", self.open_workspace, "Ctrl+Shift+O",
            "Reopen a saved set of files, charts and indicators")
        act("Save Workspace...", self.save_workspace, "Ctrl+S",
            "Save the open files, their charts and the indicators")
        act("Tester...", self.open_tester, "Ctrl+T",
            "Run a strategy file on one market and report what it did")
        self.a_stop_test = act("Stop Test", self.stop_live, None,
                               "Stop the forward test and report what it did so far")
        self.a_stop_test.setEnabled(False)
        tb.addSeparator()
        self.a_play = act("Play", self.toggle, "Space", "Start / pause the replay")
        tb.widgetForAction(self.a_play).setProperty("primary", True)
        act("Step", self.step_once, "S", "Advance a single frame")
        act("Restart", self.restart, "R", "Rewind every market to the start")
        tb.addSeparator()

        tb.addWidget(self._field("Speed"))
        self.speed = QtWidgets.QSlider(QtCore.Qt.Horizontal)
        self.speed.setRange(1, 100)
        self.speed.setValue(1)             # 1x: real time
        self.speed.setFixedWidth(220)
        self.speed.setTickPosition(QtWidgets.QSlider.TicksBelow)
        self.speed.setTickInterval(10)
        self.speed.valueChanged.connect(self._set_speed)
        tb.addWidget(self.speed)
        self.speed_label = QtWidgets.QLabel("1x")
        self.speed_label.setFixedWidth(58)
        self.speed_label.setAlignment(QtCore.Qt.AlignCenter)
        self.speed_label.setFont(QtGui.QFont(MONO, 9))
        tb.addWidget(self.speed_label)
        # Named by what they do rather than by slider position: "25x" meant
        # nothing when the knob was an event budget, and means the wrong thing
        # now that it multiplies real time.
        for name, mult, tip in (("1x", 1, "real time"),
                                ("1 min/s", 60, "a minute of market a second"),
                                ("1 hr/s", 3600, "an hour of market a second"),
                                ("1 day/s", 86400, "a trading day a second")):
            act(name, lambda _=False, m=mult: self.set_speed(m),
                None, f"Replay at {name}: {tip}")
        tb.addSeparator()
        tb.addWidget(self._field("Clock"))
        self.mode = QtWidgets.QComboBox()
        self.mode.addItems(["Independent", "Synced"])
        _tips = ("Independent: every market replays on its own events.",
                 "Synced: one simulated instant for all markets (restarts the replay).")
        self.mode.setToolTip(chr(10).join(_tips))
        self.mode.currentTextChanged.connect(self._set_mode)
        tb.addWidget(self.mode)
        tb.addSeparator()
        act("Indicators", self.edit_all_indicators, "Ctrl+I",
            "Indicators for every chart, including ones opened later."
            + chr(10) + "Each chart's own Indicators button overrides this for that chart.")
        tb.addSeparator()
        self.gpu = QtWidgets.QCheckBox("GPU")
        # --gpu sets the pyqtgraph option at import time, when there is no
        # QApplication yet and so nothing to ask about GL.  This is the first
        # moment gl_usable() can answer, so honour it here instead.
        self.gpu.setChecked(GPU and gl_usable())
        if GPU and not self.gpu.isChecked():
            pg.setConfigOptions(useOpenGL=False)
        self.gpu.setToolTip("Draw the charts through OpenGL instead of the CPU raster engine."
                            + chr(10) + "The status bar names the GPU you actually get.")
        self.gpu.toggled.connect(self._set_gpu)
        tb.addWidget(self.gpu)
        tb.addSeparator()
        self.a_wall = act("Wall", self.toggle_wall, "Ctrl+G",
                          "Every loaded market as one sparkline, in a single view")
        act("Chart All", self.chart_all, None,
            "Open a chart window for every loaded market (slow past ~50)")
        act("Tile", self.mdi.tileSubWindows, None, "Tile the market windows")
        act("Cascade", self.mdi.cascadeSubWindows)
        act("Close Charts", self.mdi.closeAllSubWindows, None, "Close the chart windows")
        act("Clear", self.clear_all, None, "Drop every loaded market")
        tb.addSeparator()
        act("Watch", lambda: self.dock.setVisible(not self.dock.isVisible()),
            "Ctrl+W", "Show / hide the market watch list")

    def _set_gpu(self, on):
        # pyqtgraph's GL curve path asks the widget for its context and does
        # not check that it got one, so with no usable GL it raises inside
        # paint for every curve of every chart, every frame.  pyqtgraph only
        # logs that, so nothing crashes -- the charts just come up empty and
        # the log fills.  Ask first, the same way make_wall does.
        if on and not gl_usable():
            self.gpu.blockSignals(True)          # or this setChecked re-enters
            self.gpu.setChecked(False)
            self.gpu.blockSignals(False)
            self.statusBar().showMessage(
                "no usable OpenGL on this machine; charts stay on the CPU raster engine", 6000)
            return
        pg.setConfigOptions(useOpenGL=on)        # applies to markets opened later
        for w in self.windows:
            w.chart.useOpenGL(on)
            w.refresh(force=True)
        self.statusBar().showMessage(
            f"charts on {gpu_name()} via OpenGL" if on else "charts on the CPU raster engine", 4000)

    @staticmethod
    def _field(text):
        lab = QtWidgets.QLabel(text)
        lab.setObjectName("field")
        lab.setContentsMargins(6, 0, 2, 0)
        return lab

    def _build_status(self):
        sb = self.statusBar()
        mono = QtGui.QFont(MONO, 9)
        self.sim = QtWidgets.QLabel("no data loaded")
        self.sim.setFont(mono)
        self.stats = QtWidgets.QLabel("")
        self.stats.setFont(mono)
        sb.addWidget(self.sim, 1)
        sb.addPermanentWidget(self.stats)

    # -- data ----------------------------------------------------------------
    def pick_files(self):
        start = next((os.path.dirname(f.path) for f in reversed(self.wmodel.feeds)),
                     os.path.join(_res_dir(), "sample_data"))
        if not os.path.isdir(start):      # an installed copy ships no sample_data
            start = os.path.join(os.path.expanduser("~"), "Documents")
        paths, _ = QtWidgets.QFileDialog.getOpenFileNames(
            self, "Open market data", start if os.path.isdir(start) else "", FILE_FILTER)
        if paths:
            self.load(paths)

    # -- workspaces ----------------------------------------------------------
    # A session is a set of files, a chart each with its own timeframe and
    # indicators, and a replay speed.  Rebuilding that by hand every morning is
    # the thing people stop bothering with, so write it to a file.

    WS_FILTER = "Market Replay workspace (*.mrw);;All files (*)"

    def save_workspace(self):
        """Write the open files, their charts and the indicators to one file."""
        if not self.wmodel.feeds:
            QtWidgets.QMessageBox.information(
                self, "Save workspace", "Open some data first.")
            return
        path, _ = QtWidgets.QFileDialog.getSaveFileName(
            self, "Save workspace",
            os.path.join(os.path.expanduser("~"), "workspace.mrw"), self.WS_FILTER)
        if not path:
            return
        if not os.path.splitext(path)[1]:
            path += ".mrw"
        ws = {
            "version": 1,
            "files": [f.path for f in self.wmodel.feeds],
            "indicators": [list(x) for x in self.indicators],
            "speed": self.speed.value(),
            "mode": self.mode.currentText(),
            "wall": self.on_wall,
            "charts": [{"path": w.feed.path,
                        "tf": TIMEFRAMES[w.tf.currentIndex()][1],
                        "view": w.view.currentText(),
                        "follow": w.follow.isChecked(),
                        "indicators": [list(x) for x in w.inds]}
                       for w in self.windows],
        }
        try:
            with open(path, "w", encoding="utf-8") as fh:
                json.dump(ws, fh, indent=1)
        except OSError as exc:
            QtWidgets.QMessageBox.warning(self, "Save workspace", str(exc))
            return
        self.statusBar().showMessage(
            f"Workspace saved: {len(ws['files'])} files, {len(ws['charts'])} charts", 4000)

    def open_workspace(self, path=None):
        """Reopen a saved workspace.  Files that have moved are reported, not fatal."""
        if not path:
            path, _ = QtWidgets.QFileDialog.getOpenFileName(
                self, "Open workspace", os.path.expanduser("~"), self.WS_FILTER)
        if not path:
            return
        # Everything that can refuse the file happens before anything is torn
        # down.  closeAllSubWindows used to run first, so a typo in the JSON
        # raised on the next line and left the charts closed and nothing
        # restored, with no message.
        try:
            with open(path, encoding="utf-8") as fh:
                ws = json.load(fh)
            if not isinstance(ws, dict):
                raise ValueError("not a workspace file")
            files = [p for p in ws.get("files", []) if isinstance(p, str)]
            inds = ind_specs(ws.get("indicators"))
            speed = max(1, min(100, int(ws.get("speed", 1) or 1)))
        except (OSError, ValueError, TypeError) as exc:
            QtWidgets.QMessageBox.warning(self, "Open workspace", str(exc))
            return
        gone = [p for p in files if not os.path.exists(p)]
        files = [p for p in files if os.path.exists(p)]
        if not files:
            QtWidgets.QMessageBox.warning(
                self, "Open workspace", "None of this workspace's files are still there.")
            return
        self.mdi.closeAllSubWindows()
        self.indicators = inds
        self.speed.setValue(speed)
        if ws.get("mode") in [self.mode.itemText(i) for i in range(self.mode.count())]:
            self.mode.setCurrentText(ws["mode"])
        self._restore = ws
        if gone:
            self._failed += [f"{os.path.basename(p)}: no longer at {p}" for p in gone]
        self.load(files)
        if not self._futures:        # every file was already open
            self._finish_workspace()

    def _finish_workspace(self):
        """Put the charts back once their feeds exist."""
        ws, self._restore = self._restore, None
        if ws is None:
            return
        by_path = {os.path.abspath(f.path): f for f in self.wmodel.feeds}
        opened = 0
        charts = ws.get("charts")
        for spec in charts if isinstance(charts, list) else ():
            if not isinstance(spec, dict):
                continue
            feed = by_path.get(os.path.abspath(str(spec.get("path", ""))))
            if feed is None:
                continue
            win = self.open_chart(feed)
            if win is None:
                continue
            opened += 1
            tf = spec.get("tf")
            names = [n for n, sec in TIMEFRAMES if sec == tf]
            if names:
                win.tf.setCurrentText(names[0])
            if spec.get("view") in (win.view.itemText(i) for i in range(win.view.count())):
                win.view.setCurrentText(spec["view"])
            win.follow.setChecked(bool(spec.get("follow", True)))
            win._changed()
            win.set_indicators(ind_specs(spec.get("indicators")) or self.indicators)
        if opened:
            self.mdi.tileSubWindows()
        elif ws.get("wall"):
            self.show_wall(True)
        self.statusBar().showMessage(
            f"Workspace restored: {len(by_path)} files, {opened} charts", 4000)
        self._update_status()

    def load(self, paths):
        """Hand the files to a thread pool; rows appear as each one is sniffed."""
        # A file already open would otherwise get a second watch row and a
        # second cursor over the same cache -- and reopening a workspace is a
        # normal thing to do twice.
        here = {os.path.abspath(f.path) for f in self.wmodel.feeds}
        here |= {os.path.abspath(p) for p, _ in self._futures}
        paths = [p for p in paths if p and os.path.abspath(p) not in here]
        if not paths:
            self._update_status()
            return
        if self._pool is None:
            self._pool = ThreadPoolExecutor(max_workers=min(16, (os.cpu_count() or 4)))
        self._auto_chart = len(paths) <= AUTO_CHART and len(self.windows) < AUTO_CHART
        self._futures += [(p, self._pool.submit(self._open_feed, p)) for p in paths]
        self.loader.start(16)
        self._update_status()

    def _open_feed(self, path):
        """Build a Feed on a worker thread, reporting conversion as it goes."""
        def said(rows):
            if rows is None:
                self._converting.pop(path, None)
            else:
                self._converting[path] = rows
        try:
            return Feed(path, progress=said)
        finally:
            self._converting.pop(path, None)

    def _drain(self):
        """Attach whatever finished loading since the last frame."""
        # attach in slices: 500 at once is a visible hitch, 8 is not
        done = [(p, f) for p, f in self._futures if f.done()][:8]
        if done:
            ready = {id(f) for _, f in done}
            self._futures = [x for x in self._futures if id(x[1]) not in ready]
            feeds = []
            for path, fut in done:
                try:
                    feed = fut.result()
                except Exception as exc:
                    self._failed.append(f"{os.path.basename(path)}: {exc}")
                    continue
                # TODO: in synced mode a late file is scanned to the clock here,
                # on this thread; move the scan into the worker if it ever stalls.
                self.clock.add(feed)
                feeds.append(feed)
            self.wmodel.add(feeds)
            if self._auto_chart:
                for feed in feeds:
                    self.open_chart(feed)
        if not self._futures:
            self.loader.stop()
            if self._restore is not None:
                self._finish_workspace()
            elif self._auto_chart and self.windows:
                self.mdi.tileSubWindows()
            elif self.wmodel.feeds and not self.windows:
                self.show_wall(True)   # too many to chart: show them all at once
            if self._failed:
                QtWidgets.QMessageBox.warning(self, "Could not load",
                                              chr(10).join(self._failed[:20]))
                self._failed = []
        self._update_status()

    def open_chart(self, feed):
        for w in self.windows:
            if w.feed is feed:
                self.mdi.setActiveSubWindow(w.parentWidget())
                return w
        w = MarketWindow(feed, self.close_window)
        sub = self.mdi.addSubWindow(w)
        sub.setWindowIcon(blank_icon())      # else Qt draws its own logo here
        sub.resize(760, 420)
        sub.show()
        self.windows.append(w)
        if self.indicators:
            w.set_indicators(self.indicators)
        w.refresh(force=True)
        self._update_status()
        return w

    def edit_all_indicators(self):
        picked = IndicatorDialog.pick(self, self.indicators, "Indicators -- every chart")
        if picked is None:
            return
        self.indicators = picked
        for w in self.windows:
            w.set_indicators(picked)

    # -- tester --------------------------------------------------------------
    def open_tester(self):
        """Ask for a strategy and rules, then run it on one market."""
        if not self.wmodel.feeds:
            QtWidgets.QMessageBox.information(
                self, "Tester", "Open a data file first (Ctrl+O), then run a strategy on it.")
            return
        if self._test is not None:
            QtWidgets.QMessageBox.information(
                self, "Tester", "A run is already going. Wait for it to finish.")
            return
        # One pool does conversions and runs both.  Opening 499 files queues 499
        # jobs, so a run submitted next waits for every one of them -- while the
        # status bar said TESTING, because that branch comes first.
        if self._futures:
            QtWidgets.QMessageBox.information(
                self, "Tester", "Files are still loading. Wait for them to finish, "
                "then run the strategy.")
            return
        charted = {id(w.feed): TIMEFRAMES[w.tf.currentIndex()][1] for w in self.windows}
        dlg = TesterDialog(self, self.wmodel.feeds, lambda f: charted.get(id(f)))
        if dlg.exec() != QtWidgets.QDialog.Accepted:
            return
        strategy_path, strategy, rules_text, feed, tf = dlg.picked()
        try:
            rules, _ = bt.parse_rules(rules_text)
        except bt.StrategyError as exc:
            QtWidgets.QMessageBox.warning(self, "Tester", str(exc))
            return
        if dlg.live.isChecked():
            self._start_live(feed, tf, strategy, rules, strategy_path)
            return
        self.stop_live(report=False)       # one set of marks on the chart at a time
        if self._pool is None:
            self._pool = ThreadPoolExecutor(max_workers=min(16, (os.cpu_count() or 4)))
        # Off the UI thread: the loop is the user's own Python, and a long file
        # would freeze the window for as long as it takes.
        self._test_at = (0, 0)
        self._test_stop = False
        fut = self._pool.submit(self._run_test, feed, tf, strategy, rules, strategy_path)
        self._test = (fut, feed, tf)
        self.testing.start(100)
        self._update_status()

    def closeEvent(self, ev):
        # Stop a run first: its thread is not a daemon, so quitting would wait
        # for it -- 20 seconds on a 5 M-bar file.
        self._test_stop = True
        super().closeEvent(ev)

    # -- forward test ----------------------------------------------------------
    def _start_live(self, feed, tf, strategy, rules, strategy_path, from_start=False):
        """Trade `feed` bar by bar as the replay closes each bar.

        On the UI thread, a few bars a frame, inside the frame's data step so
        the replay's own budget slows down for a slow strategy rather than
        dropping frames.  Trading starts at the bar the replay is on; what came
        before is history the strategy reads but cannot trade, which is what
        switching a strategy on in a live account looks like.
        """
        if self._live is not None:
            self.stop_live(report=False)
        own = feed if abs(feed.tf - tf) < 1e-9 else Feed(feed.path, tf=tf)
        bars = own.all_bars()
        bts = np.asarray(bars["ts"])
        first = 0 if from_start else self._closed(feed, bts)

        def fn(b, pos):
            # shortcut: a bar count, not a clock, so history is never traded
            return None if b["ts"].size <= first else strategy(b, pos)

        live = bt.Live(bars, fn, rules)
        live.res.live = True
        live.res.tf, live.res.market = float(tf), feed.name
        live.res.strategy = os.path.basename(strategy_path)
        self._live = {"live": live, "feed": feed, "ts": bts, "tf": float(tf),
                      "args": (feed, tf, rules, strategy_path), "shown": None}
        for w in self.windows:
            if w.feed is feed and feed.kind == "tick" and \
                    abs(TIMEFRAMES[w.tf.currentIndex()][1] - tf) > 1e-9:
                w.tf.setCurrentText(fmt_tf(tf))
        self.a_stop_test.setEnabled(True)
        self._tick_live()
        self.statusBar().showMessage(
            f"forward test on {feed.name}: press Play, the strategy trades each bar as it closes",
            6000)
        self._update_status()

    @staticmethod
    def _closed(feed, bts):
        """How many of these bars the replay has closed so far."""
        if feed.eof:
            return bts.size
        if feed.kind != "tick":
            return feed.i                  # a bar file delivers whole bars
        if not feed.i:
            return 0
        # the bar the newest tick falls in is still forming
        now = float(feed.ts[feed.i - 1])
        return max(0, int(np.searchsorted(bts, now, "right")) - 1)

    def _tick_live(self):
        """Trade whatever bars closed since the last frame, and show it."""
        L = self._live
        if L is None:
            return
        live, feed = L["live"], L["feed"]
        closed = self._closed(feed, L["ts"])
        if live.at and closed <= live.at:
            # Restart rewound the replay.  Start over with the module loaded
            # afresh, so anything the strategy kept in globals starts over too.
            f, tf, rules, path = L["args"]
            try:
                fn = bt.load_strategy(path)
            except bt.StrategyError as exc:
                self.stop_live(report=False)
                QtWidgets.QMessageBox.warning(self, "Forward test", str(exc))
                return
            self._start_live(f, tf, fn, rules, path, from_start=True)
            return
        live.advance(closed)
        key = (len(live.res.trades), live.pos, live.entry_i)
        if key != L["shown"]:
            L["shown"] = key
            open_pos = (live.entry_i, live.entry, live.pos > 0) if live.pos else None
            for w in self.windows:
                if w.feed is feed:
                    w.set_trades(live.res, open_pos)
        if live.finished:
            self.stop_live()

    def stop_live(self, report=True):
        """End the forward test.  The marks stay on the chart."""
        L, self._live = self._live, None
        self.a_stop_test.setEnabled(False)
        if L is None:
            return
        if report:
            res = L["live"].snapshot()
            rep = TesterReport(self, res, f"{res.strategy}  (forward test)")
            rep.setAttribute(QtCore.Qt.WA_DeleteOnClose)
            rep.show()
        self._update_status()

    def _live_text(self):
        L = self._live
        if L is None:
            return ""
        live = L["live"]
        cap = float(live.res.rules["capital"])
        eq = live.equity
        side = ("LONG" if live.pos > 0 else "SHORT") if live.pos else "FLAT"
        at = f" {live.qty:,.6g} @ {live.entry:,.6g}" if live.pos else ""
        return (f"   |   TEST {L['feed'].name}  {side}{at}   equity {eq:,.2f} "
                f"({100.0 * (eq - cap) / cap:+.2f}%)   {len(live.res.trades):,} trades")

    def _run_test(self, feed, tf, strategy, rules, strategy_path):
        """The run itself, on a worker thread.  Touches no widget."""
        def said(i, n):
            self._test_at = (i, n)
            return not self._test_stop
        # The chart's own feed is shared with the replay, so a run must not
        # retimeframe it under the user.  Read the bars from a feed of its own.
        own = feed if abs(feed.tf - tf) < 1e-9 else Feed(feed.path, tf=tf)
        res = bt.run(own.all_bars(), strategy, rules, progress=said)
        res.tf, res.market = float(tf), feed.name
        res.strategy = os.path.basename(strategy_path)
        return res

    def _drain_test(self):
        """Pick the finished run up on the UI thread and show it."""
        if self._test is None:
            self.testing.stop()
            return
        fut, feed, tf = self._test
        if not fut.done():
            self._update_status()
            return
        self._test = None
        self.testing.stop()
        try:
            res = fut.result()
        except bt.StrategyError as exc:
            QtWidgets.QMessageBox.warning(self, "Tester", str(exc))
            self._update_status()
            return
        except Exception as exc:
            QtWidgets.QMessageBox.warning(self, "Tester",
                                          f"the run failed: {type(exc).__name__}: {exc}")
            self._update_status()
            return
        # Mark the trades on every chart of that market whose timeframe matches,
        # so they arrive with the bars as the replay plays, at any speed.
        for w in self.windows:
            if w.feed is feed:
                if abs(TIMEFRAMES[w.tf.currentIndex()][1] - tf) > 1e-9 and feed.kind == "tick":
                    w.tf.setCurrentText(fmt_tf(tf))
                w.set_trades(res)
        report = TesterReport(self, res, res.strategy)
        report.setAttribute(QtCore.Qt.WA_DeleteOnClose)
        report.show()
        self._update_status()

    @property
    def on_wall(self):
        return self.stack.currentWidget() is self.wall_host

    def show_wall(self, on):
        self.stack.setCurrentWidget(self.wall_host if on else self.mdi)
        self.a_wall.setText("Charts" if on else "Wall")
        self.wall.update()

    def toggle_wall(self):
        self.show_wall(not self.on_wall)

    def _pick_from_wall(self, feed):
        self.show_wall(False)
        self.open_chart(feed)

    def chart_all(self):
        """Chart every market. Opened a few per tick so the window stays alive."""
        have = {id(w.feed) for w in self.windows}
        self._to_chart = [f for f in self.wmodel.feeds if id(f) not in have]
        if self._to_chart:
            self.charter.start(0)

    def _chart_some(self):
        for feed in self._to_chart[:8]:
            self.open_chart(feed)
        del self._to_chart[:8]
        if not self._to_chart:
            self.charter.stop()
            self.mdi.tileSubWindows()
        self._update_status()

    def close_window(self, w):
        """Closing a chart hides the market, it does not unload it."""
        if w in self.windows:
            self.windows.remove(w)
        self._update_status()

    def clear_all(self):
        self.stop_live(report=False)
        self.mdi.closeAllSubWindows()
        for feed in list(self.wmodel.feeds):
            self.clock.remove(feed)
        self.wmodel.clear()
        self._update_status()

    # -- replay --------------------------------------------------------------
    def _set_mode(self, text):
        self.clock.set_mode(text.lower())
        self._tick_live()
        for w in self.windows:
            w.refresh(force=True)
        self.statusBar().showMessage(f"clock mode: {text.lower()} - replay restarted", 4000)
        self._update_status()

    def set_speed(self, mult):
        """Replay at exactly this multiple of real time.

        The slider quantises, so a preset moves the handle to the nearest notch
        and then sets the exact speed -- pressing "1 min/s" should give 60x,
        not the 57x the nearest notch happens to be.
        """
        self.speed.blockSignals(True)
        self.speed.setValue(slider_for(mult))
        self.speed.blockSignals(False)
        self.clock.speed = float(mult)
        self.speed_label.setText(fmt_speed(mult))

    def _set_speed(self, v):
        # Squared, so one slider covers real time up to 10,000x -- a trading
        # day in a couple of seconds -- without the bottom half being useless.
        self.clock.speed = speed_of(v)
        self.speed_label.setText(fmt_speed(self.clock.speed))

    def toggle(self):
        # markets, not chart windows: a market with no chart open still replays
        if not self.clock.feeds:
            self.pick_files()
            return
        if self.clock.done:
            self.restart()
        self.playing = not self.playing
        self.a_play.setText("Pause" if self.playing else "Play")

    def step_once(self):
        self.playing = False
        self.a_play.setText("Play")
        self.clock.step(budget=1)      # one row per feed, whatever the speed
        self._tick_live()
        for w in self.windows:
            w.refresh()
        self._update_status()

    def restart(self):
        self.clock.restart()
        self._tick_live()
        for w in self.windows:
            w.refresh(force=True)
        self._update_status()

    def _frame(self, dt=None):
        # dt overrides the measured frame time, for tests that drive the loop
        # faster than real time.  A stall needs no clamp: cap below limits the
        # rows a frame may move, and a feed only moves its clock as far as the
        # rows it actually consumed, so the replay falls behind instead of
        # leaping.
        now = time.perf_counter()
        dt_real = dt if dt else max(1e-6, now - self._last_frame)
        self._last_frame = now
        if not self.playing or not self.clock.feeds:
            return
        slot = 1.0 / self.fps
        t0 = time.perf_counter()
        n = self.clock.step(dt_real,
                            cap=max(1, self._events // max(1, len(self.clock.feeds))))
        self._tick_live()
        step = time.perf_counter() - t0
        # Hold the data step to ~40% of the frame and leave the rest for drawing.
        # Without this, a high speed on 500 markets asks for more events than any
        # machine can move in 33 ms and every frame runs long.
        if step > slot * STEP_SHARE:
            self._events = max(64, int(self._events * 0.6))
        elif step < slot * STEP_SHARE * 0.7:
            self._events = min(4_000_000, int(self._events * 1.12) + 64)
        self._eps = 0.8 * self._eps + 0.2 * (n / dt_real)
        # everything in the last frame that was not the data step: Qt does the
        # actual rasterising after refresh() returns, so it cannot be timed directly
        self._paint_round(max(0.0, dt_real - self._step))
        self._step = step
        if self.clock.done:
            self.playing = False
            self.a_play.setText("Play")
        if self.on_wall:
            self.wall.ask()
        if now >= self._watch_due:
            self._watch_due = now + 1.0 / WATCH_HZ
            top = self.watch.rowAt(0)
            bot = self.watch.rowAt(self.watch.viewport().height() - 1)
            self.wmodel.tick(max(0, top), None if bot < 0 else bot + 1)
            self._update_status()

    def _paint_round(self, painted):
        """Repaint a slice of the charts each frame, as many as the frame can afford.

        Charts that are minimised, scrolled out of the MDI view or behind another
        window are skipped entirely.  How many of the rest get repainted is set by
        how much of the last frame went on anything but the data step, so a busy
        data step cannot starve the charts and slow painting cannot starve the data.
        """
        # visibleRegion() is exact about occlusion but walks every sibling window,
        # so it costs O(windows^2) a frame -- 389 ms at 50 charts.  A geometry
        # test is O(1) and wrong only for a chart fully hidden behind another.
        area = self.mdi.viewport().rect()
        live = [w for w in self.windows
                if (sub := w.parentWidget()) is not None and not sub.isMinimized()
                and sub.isVisible() and area.intersects(sub.geometry())]
        k = len(live)
        if not k:
            return
        if painted > PAINT_SHARE / self.fps:
            self._per_frame, self._ontime = max(1, self._per_frame - 1), 0
        elif self._per_frame < k:
            self._ontime += 1
            if self._ontime >= 2:
                self._per_frame, self._ontime = self._per_frame + 1, 0
        take = min(k, self._per_frame)
        for j in range(take):
            live[(self._cursor + j) % k].refresh()
        self._cursor = (self._cursor + take) % k

    def _say(self, label, text):
        """setText repaints even when the text is identical; ten times a second
        across a status bar's worth of labels, that is measurable."""
        if self._said.get(label) != text:
            self._said[label] = text
            label.setText(text)

    def _update_status(self):
        if self._test is not None:
            done, total = self._test_at
            where = f"  {done:,} of {total:,} bars" if total else ""
            self._say(self.sim, f"TESTING   running the strategy{where}")
            return
        if self._futures:
            n = len(self.wmodel.feeds)
            self._say(self.sim, f"LOADING   {n} of {n + len(self._futures)} markets ready")
            # First open of a file converts it, which on a very large one is
            # minutes to hours.  Say so, or the window looks hung.
            busy = sorted(self._converting.items(), key=lambda kv: -kv[1])[:2]
            self._say(self.stats, "   ".join(
                f"converting {os.path.basename(p)}  {r:,} rows" for p, r in busy))
            return
        if self._to_chart:
            self._say(self.sim, f"OPENING CHARTS   {len(self.windows)} done, "
                             f"{len(self._to_chart)} to go")
            return
        if not self.wmodel.feeds:
            self._say(self.sim, "no data loaded  -  Ctrl+O to open CSV / Parquet / Feather / JSON / Excel")
            self._say(self.stats, "")
            return
        state = "DONE" if self.clock.done else ("PLAYING" if self.playing else "PAUSED")
        label = "sim time" if self.clock.mode == "synced" else "latest"
        self._say(self.sim, f"{state:>7}   {label}  {fmt_time(self.clock.t)}   "
                            f"[{self.clock.mode}]{self._live_text()}")
        self._say(self.stats, f"{len(self.wmodel.feeds)} markets / {len(self.windows)} charts   "
                           f"{self.clock.events:,} events   {self._eps:,.0f} ev/s   "
                           f"{fmt_speed(self.clock.speed)} real time ")


STYLE = f"""
QMainWindow, QWidget {{ background:{BG}; color:{FG};
                        font-family:"{UI_FONT}"; font-size:12px; }}
QMdiArea {{ background:{CANVAS}; }}
QMdiSubWindow {{ background:{BG}; border:1px solid {LINE}; }}

QFrame#head {{ background:{PANEL}; border-bottom:1px solid {LINE}; }}
QLabel#symbol {{ font-family:"{SERIF}"; font-size:15px; color:{FG}; padding-right:2px; }}
QLabel#badge  {{ font-size:10px; color:{DIM}; border:1px solid {LINE}; border-radius:7px;
                 padding:1px 7px; background:{BG}; }}
QLabel#field  {{ color:{DIM}; font-size:11px; }}

QToolBar {{ background:{PANEL}; border:0; border-bottom:1px solid {LINE};
            padding:6px 8px; spacing:4px; }}
QToolBar::separator {{ background:{LINE}; width:1px; margin:4px 8px; }}
QToolButton {{ color:{FG}; padding:5px 11px; border:1px solid transparent; border-radius:6px; }}
QToolButton:hover {{ background:{BG}; border-color:{LINE}; }}
QToolButton:pressed {{ background:{GRID}; }}
QToolButton[primary="true"] {{ background:{ACCENT}; color:{ON_ACCENT}; border-color:{ACCENT}; }}
QToolButton[primary="true"]:hover {{ background:{ACCENT_HI}; border-color:{ACCENT_HI}; }}

QComboBox {{ background:{BG}; color:{FG}; border:1px solid {LINE}; border-radius:6px;
             padding:3px 8px; min-width:76px; }}
QComboBox:hover {{ border-color:{DIM}; }}
QComboBox::drop-down {{ border:0; width:16px; }}
QComboBox QAbstractItemView {{ background:{BG}; color:{FG}; border:1px solid {LINE};
                               padding:3px; selection-background-color:{GRID};
                               selection-color:{FG}; outline:0; }}
QComboBox:disabled {{ color:{DIM}; background:{PANEL}; }}

QCheckBox {{ color:{FG}; spacing:6px; }}

QStatusBar {{ background:{PANEL}; color:{DIM}; border-top:1px solid {LINE}; }}
QStatusBar::item {{ border:0; }}

QSlider::groove:horizontal {{ height:4px; background:{GRID}; border-radius:2px; }}
QSlider::handle:horizontal {{ width:13px; margin:-6px 0; background:{BG};
                              border:1px solid {ACCENT}; border-radius:7px; }}
QSlider::handle:horizontal:hover {{ background:{ACCENT}; }}
QSlider::sub-page:horizontal {{ background:{ACCENT}; border-radius:2px; }}

QLabel {{ color:{FG}; }}
QToolTip {{ background:{PANEL}; color:{FG}; border:1px solid {LINE}; padding:4px 6px; }}
QMessageBox {{ background:{BG}; }}
"""


def style_app(app):
    """Font and palette; Fusion paints checkmarks and MDI title bars from these."""
    app.setStyle("Fusion")
    app.setFont(QtGui.QFont(UI_FONT, 9))
    pal = app.palette()
    P = QtGui.QPalette
    for role, colour in ((P.Window, BG), (P.WindowText, FG), (P.Base, BG),
                         (P.AlternateBase, PANEL), (P.Text, FG), (P.Button, PANEL),
                         (P.ButtonText, FG), (P.Highlight, ACCENT),
                         (P.HighlightedText, ON_ACCENT), (P.ToolTipBase, PANEL),
                         (P.ToolTipText, FG), (P.PlaceholderText, DIM)):
        pal.setColor(role, QtGui.QColor(colour))
    pal.setColor(P.Disabled, P.Text, QtGui.QColor(DIM))
    pal.setColor(P.Disabled, P.ButtonText, QtGui.QColor(DIM))
    app.setPalette(pal)


def detach_console():
    """Double-clicked from a shortcut? Then the console window that Windows just
    opened is ours alone, and an app should not show one -- close it. Started from
    a shell, that shell is attached too, so keep the console and keep printing.

    This is what pythonw.exe would have done, except it isn't always installed.
    """
    k = ctypes.windll.kernel32
    buf = (ctypes.c_uint * 2)()
    try:
        if k.GetConsoleProcessList(buf, 2) != 1:
            return
    except OSError:
        return
    sys.stdout = sys.stderr = open(os.devnull, "w")   # the handles die with it
    k.FreeConsole()


def main():
    if sys.platform == "win32":
        detach_console()
        # without an AppUserModelID the taskbar groups us under python.exe
        # and shows its icon instead of ours
        ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID("MarketReplay")
    app = QtWidgets.QApplication(sys.argv)
    if os.path.exists(ICON):
        app.setWindowIcon(QtGui.QIcon(ICON))
    style_app(app)
    win = MainWindow([a for a in sys.argv[1:] if not a.startswith("-")])
    win.show()
    sys.exit(app.exec())


if __name__ == "__main__":
    main()
