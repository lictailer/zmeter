"""Qt side of the watchdog (``zcore/watchdog.py``).

``attach(app)`` gives the watchdog what only the window thread can give:

- the heartbeat: a timer on the window thread calls ``Watchdog.beat`` every
  ``BEAT_MS``. Every ZMeter window is served by this one thread, so the
  heartbeat stops whenever any of them stops responding;
- Qt's fatal message. PyQt6 ends the program with ``qFatal`` when a slot
  raises an error nobody handles, and the traceback is that message. The
  handler copies it into the watchdog log and passes every message on, so
  what the console shows and what the program does stay the same.

Nothing happens when no watchdog was started (tests, scripts).
"""

from __future__ import annotations

import atexit
import sys

from PyQt6 import QtCore

from zcore import watchdog

BEAT_MS = 500

_handler = None  # the installed message handler, kept alive here


def attach(app):
    """Connect the process-wide watchdog to ``app``; call on the window
    thread right after the ``QApplication`` exists. Returns the heartbeat
    timer, or ``None`` without a watchdog."""
    dog = watchdog.active()
    if dog is None:
        return None
    timer = QtCore.QTimer(app)
    timer.setInterval(BEAT_MS)
    timer.timeout.connect(dog.beat)
    dog.watch_window()
    timer.start()
    _install_message_handler(dog)
    return timer


def _install_message_handler(dog) -> None:
    global _handler
    if _handler is not None:
        return

    def handler(message_type, context, message):
        if message_type == QtCore.QtMsgType.QtFatalMsg:
            try:
                dog.log_error(
                    "UNHANDLED ERROR, ZMeter is closing (Qt fatal message)", message
                )
            except Exception:  # noqa: BLE001 - logging must never add a failure
                pass
        if previous is not None:
            previous(message_type, context, message)
            return
        stream = sys.stderr
        if stream is not None:
            try:
                print(
                    QtCore.qFormatLogMessage(message_type, context, message),
                    file=stream,
                    flush=True,
                )
            except Exception:  # noqa: BLE001 - a closed console is not an error
                pass

    previous = QtCore.qInstallMessageHandler(handler)
    _handler = handler

    def restore() -> None:
        global _handler
        if _handler is handler:
            QtCore.qInstallMessageHandler(previous)
            _handler = None

    # Before the interpreter is torn down: Qt must not call into Python then.
    atexit.register(restore)
