"""Draw the app icon. Run once after changing the palette:

    python icon.py            ->  marketreplay.ico

Every size is drawn at its own resolution, not downscaled from one big image:
at 16 px a scaled-down version of the full artwork is unreadable mush.
"""
import struct
import sys

from PySide6 import QtCore, QtGui

from app import ACCENT, DOWN, ICON, PANEL, UP

SIZES = (16, 32, 48, 64, 128, 256)
BIG = (  # x, body top, body height, wick top, wick bottom, colour -- in 256ths
    (52, 150, 56, 126, 216, UP),
    (108, 94, 72, 70, 188, DOWN),
    (164, 56, 62, 42, 142, UP),
)
SMALL = (  # two fat candles, no tile: at 16 px the border would eat them
    (34, 126, 76, 92, 218, DOWN),
    (138, 54, 88, 34, 166, UP),
)


def draw(s):
    k = s / 256
    img = QtGui.QImage(s, s, QtGui.QImage.Format_ARGB32_Premultiplied)
    img.fill(QtCore.Qt.transparent)
    p = QtGui.QPainter(img)
    # small sizes: whole pixels and no antialiasing, or the candles turn to fog
    p.setRenderHint(QtGui.QPainter.Antialiasing, s > 48)
    r = (lambda v: float(round(v))) if s <= 48 else (lambda v: v)
    if s >= 32:
        w = max(1.0, 10 * k)
        p.setBrush(QtGui.QColor(PANEL))
        p.setPen(QtGui.QPen(QtGui.QColor(ACCENT), w))
        p.drawRoundedRect(QtCore.QRectF(r(w), r(w), r(s - 2 * w), r(s - 2 * w)),
                          46 * k, 46 * k)
        bars, body = BIG, 40
    else:
        bars, body = SMALL, 84
    for x, by, bh, wt, wb, colour in bars:
        c = QtGui.QColor(colour)
        p.setPen(QtGui.QPen(c, max(1.0, 8 * k), QtCore.Qt.SolidLine, QtCore.Qt.FlatCap))
        p.drawLine(QtCore.QPointF(r((x + body / 2) * k), r(wt * k)),
                   QtCore.QPointF(r((x + body / 2) * k), r(wb * k)))
        p.setPen(QtCore.Qt.NoPen)
        p.setBrush(c)
        p.drawRect(QtCore.QRectF(r(x * k), r(by * k), r(body * k), r(bh * k)))
    p.end()
    return img


def png(img):
    buf = QtCore.QBuffer()
    buf.open(QtCore.QIODevice.WriteOnly)
    assert img.save(buf, "PNG")
    return bytes(buf.data())


def write_ico(path, sizes=SIZES):
    """Vista-era .ico: a directory of PNG-compressed images, one per size."""
    blobs = [png(draw(s)) for s in sizes]
    head = struct.pack("<HHH", 0, 1, len(sizes))
    off = len(head) + 16 * len(sizes)
    for s, blob in zip(sizes, blobs):
        head += struct.pack("<BBBBHHII", s & 0xFF, s & 0xFF, 0, 0, 1, 32, len(blob), off)
        off += len(blob)
    with open(path, "wb") as fh:
        fh.write(head + b"".join(blobs))


if __name__ == "__main__":
    QtGui.QGuiApplication(sys.argv)          # QPainter wants a platform instance
    write_ico(ICON)
    back = QtGui.QIcon(ICON)                 # and Windows can read every size back
    assert sorted(sz.width() for sz in back.availableSizes()) == sorted(SIZES), \
        back.availableSizes()
    print("wrote", ICON, sorted(SIZES))
