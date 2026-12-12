"""Watchdog scenarios that need their own process (tests/test_watchdog.py).

    python tests/watchdog_scenario.py <mode> <log directory>

``freeze``      a slot blocks the window thread of a real QApplication
``slot_error``  a slot raises an error nobody handles (PyQt6 ends the program)
``crash``       the process dies with a segmentation fault
``held``        one call keeps the Python interpreter lock

Offscreen Qt only; no device code is imported.
"""

import ctypes
import faulthandler
import os
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from zcore import watchdog  # noqa: E402

FAST = dict(window_freeze_s=0.3, snapshot_every_s=0.3, poll_s=0.03)


def _qt_app():
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    from PyQt6 import QtCore, QtWidgets

    from zui import watchdog_timer

    watchdog_timer.BEAT_MS = 20
    app = QtWidgets.QApplication([])
    watchdog_timer.attach(app)
    return app, QtCore


def blocking_slot():
    time.sleep(1.0)


def failing_slot():
    raise ValueError("boom in slot")


def held_call():
    # PyDLL keeps the interpreter lock for the whole call.
    if sys.platform == "win32":
        ctypes.PyDLL("kernel32").Sleep(1200)
    else:
        ctypes.PyDLL(None).usleep(1_200_000)


def main(mode, log_dir):
    if mode == "freeze":
        watchdog.start(log_dir, python_held_s=None, **FAST)
        app, QtCore = _qt_app()
        QtCore.qWarning("a plain Qt warning")
        QtCore.QTimer.singleShot(200, blocking_slot)
        QtCore.QTimer.singleShot(1800, app.quit)
        app.exec()
        return 0
    if mode == "slot_error":
        watchdog.start(log_dir, python_held_s=None, **FAST)
        app, QtCore = _qt_app()
        QtCore.QTimer.singleShot(100, failing_slot)
        QtCore.QTimer.singleShot(1500, app.quit)
        app.exec()
        return 0
    if mode == "crash":
        watchdog.start(log_dir, python_held_s=None, **FAST)
        if sys.platform == "win32":
            # No Windows error dialog for this deliberate crash.
            ctypes.windll.kernel32.SetErrorMode(0x0001 | 0x0002)
        faulthandler._sigsegv()
        return 0
    if mode == "held":
        dog = watchdog.start(log_dir, **FAST)
        dog.watch_window()
        for _ in range(10):
            dog.beat()
            time.sleep(0.03)
        held_call()
        for _ in range(10):
            dog.beat()
            time.sleep(0.03)
        return 0
    raise SystemExit(f"unknown mode {mode!r}")


if __name__ == "__main__":
    sys.exit(main(sys.argv[1], sys.argv[2]))
