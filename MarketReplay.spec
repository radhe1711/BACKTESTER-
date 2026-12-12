# -*- mode: python ; coding: utf-8 -*-
"""PyInstaller build for Market Replay.  Used by .github/workflows/release.yml.

Build it by hand with:  pyinstaller MarketReplay.spec

The app needs QtCore, QtGui, QtWidgets and QtOpenGL and nothing else from Qt,
but PySide6 on disk is about 700 MB, 205 MB of which is the Chromium that
backs QtWebEngine.  Excluding what the app never imports keeps the installer
near 60 MB instead of a third of a gigabyte, so the excludes below are not
tidiness -- they are most of the download.
"""
import os

block_cipher = None

# Qt modules the app and pyqtgraph never touch.  QtSvg stays: pyqtgraph's
# image export uses it.  QtOpenGLWidgets stays: it is the GPU viewport.
_UNUSED_QT = """
    QtWebEngineCore QtWebEngineWidgets QtWebEngineQuick QtWebChannel
    QtQml QtQuick QtQuick3D QtQuickWidgets QtQuickControls2
    Qt3DCore Qt3DRender Qt3DInput Qt3DLogic Qt3DAnimation Qt3DExtras
    QtCharts QtDataVisualization QtGraphs QtMultimedia QtMultimediaWidgets
    QtBluetooth QtNfc QtPositioning QtLocation QtSerialPort QtSerialBus
    QtSql QtTest QtHelp QtDesigner QtUiTools QtRemoteObjects QtScxml
    QtSensors QtStateMachine QtTextToSpeech QtWebSockets QtNetworkAuth
    QtPdf QtPdfWidgets QtSpatialAudio QtHttpServer QtDBus
""".split()

excludes = ["PySide6.%s" % m for m in _UNUSED_QT] + [
    "tkinter", "matplotlib", "scipy", "IPython", "notebook", "jupyter",
    "pytest", "setuptools", "pip", "sqlite3", "PyQt5", "PyQt6", "PySide2",
    "lxml", "PIL", "cryptography",     # pandas/openpyxl optional extras
]

# Arrow ships one shared library per feature and PyInstaller copies them all.
# Only Flight (gRPC) and S3 are safe to drop: ldd shows pyarrow's compiled
# modules link libarrow, acero, compute, dataset, python, substrait and
# parquet directly, so dropping any of those stops the program at import.
# Checked, not guessed -- an earlier build that also dropped substrait and
# dataset died with "libarrow_substrait.so.2600: cannot open shared object".
_DEAD_LIBS = ("libarrow_flight", "libarrow_s3", "libarrow_python_flight")


def _strip(binaries):
    keep, dropped = [], 0
    for entry in binaries:
        name = os.path.basename(entry[0]).lower()
        if any(d in name for d in _DEAD_LIBS):
            dropped += 1
            continue
        keep.append(entry)
    print("spec: dropped %d unused Arrow/feature libraries" % dropped)
    return keep

a = Analysis(
    ["app.py"],
    pathex=[],
    binaries=[],
    # The example strategy ships too: the Tester tells people to copy it,
    # and an installed copy has no source tree to copy it from.
    datas=[("marketreplay.ico", "."), ("strategies", "strategies")],
    hiddenimports=["pyarrow.lib", "pyarrow._csv", "pyarrow._json", "pyarrow._feather"],
    hookspath=[],
    runtime_hooks=[],
    excludes=excludes,
    win_no_prefer_redirects=False,
    win_private_assemblies=False,
    cipher=block_cipher,
    noarchive=False,
)
pyz = PYZ(a.pure, a.zipped_data, cipher=block_cipher)

exe = EXE(
    pyz, a.scripts, [],
    exclude_binaries=True,
    name="MarketReplay",
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    console=False,                 # no console window behind the GUI
    icon="marketreplay.ico" if os.path.exists("marketreplay.ico") else None,
)
coll = COLLECT(
    exe, _strip(a.binaries), a.zipfiles, a.datas,
    strip=False, upx=False, name="MarketReplay",
)
