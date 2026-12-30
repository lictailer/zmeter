"""A thread that runs one function and keeps its result."""

from __future__ import annotations

import traceback
from typing import Callable

from PyQt6 import QtCore


class JobThread(QtCore.QThread):
    """Run ``operation`` in ``run()``. After ``finished``: ``value``, or
    ``error`` with its ``traceback_text``.

    There is no worker object that is moved to the thread and deleted there.
    Qt holds an internal lock while it deletes such an object and then waits
    for Python; a window thread that builds widgets at that moment holds
    Python and waits for the same lock, so the whole program stopped for good
    (about 1 in 600 scans in a test). Connect only ``finished``, and delete
    the thread from the thread that made it.
    """

    def __init__(self, operation: Callable[[], object], parent=None) -> None:
        super().__init__(parent)
        self._operation = operation
        self.done = False
        self.value: object = None
        self.error: Exception | None = None
        self.traceback_text = ""

    def run(self) -> None:
        try:
            self.value = self._operation()
        except Exception as exc:
            self.error = exc
            self.traceback_text = traceback.format_exc()
        self.done = True
