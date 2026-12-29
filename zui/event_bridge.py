"""Re-emit ``zcore`` events on the Qt GUI thread (ADR 004, decision 6).

The device Runner publishes events on an ``EventBus`` from its own threads.
Widgets may only be touched on the GUI thread, so a panel never subscribes to
the bus directly. ``QtEventBridge`` subscribes instead and hands every event
to the thread the bridge lives in (the GUI thread) through a queued signal::

    bridge = QtEventBridge(runner.bus, parent=panel)
    bridge.event.connect(panel.on_event)            # every event
    bridge.value_changed.connect(panel.on_value)    # only ValueChanged

Every item goes through one queued connection, so the GUI thread sees events
in the order they were published, also when some were published on the GUI
thread itself. ``post(item)`` hands any other object (a finished future's
``Result``, for example) to the GUI thread through the same queue, so it
arrives after the events published before it.

``close()`` unsubscribes; deleting the bridge (for example with its parent
panel) does too. Items still queued after ``close()`` are dropped.
"""

import contextlib
import threading

from PyQt6 import QtCore

from zcore.events import LogEntry, Progress, ScanAdmission, StateChanged, ValueChanged


class QtEventBridge(QtCore.QObject):
    """Subscribes to ``bus`` and re-emits each event on the bridge's thread.

    Signals: ``event`` for every item; ``value_changed``, ``state_changed``,
    ``log_entry``, ``progress`` and ``scan_admission`` for the matching event
    types. Create the bridge on the GUI thread.
    """

    event = QtCore.pyqtSignal(object)
    value_changed = QtCore.pyqtSignal(object)
    state_changed = QtCore.pyqtSignal(object)
    log_entry = QtCore.pyqtSignal(object)
    progress = QtCore.pyqtSignal(object)
    scan_admission = QtCore.pyqtSignal(object)

    # Internal: emitted on any thread, delivered on the bridge's thread.
    _queued = QtCore.pyqtSignal(object)

    def __init__(self, bus, parent=None):
        super().__init__(parent)
        self._bus = bus
        self._lock = threading.Lock()
        self._closed = False
        self._typed = (
            (ValueChanged, self.value_changed),
            (StateChanged, self.state_changed),
            (LogEntry, self.log_entry),
            (Progress, self.progress),
            (ScanAdmission, self.scan_admission),
        )
        self._queued.connect(self._deliver, QtCore.Qt.ConnectionType.QueuedConnection)
        handler = self.post
        bus.subscribe(handler)
        # Deleting the bridge without close() still unsubscribes. The lambda
        # holds the bus and the handler, not the dying Qt object.
        self._unsubscribe_on_delete = self.destroyed.connect(lambda *_: bus.unsubscribe(handler))

    @property
    def closed(self) -> bool:
        with self._lock:
            return self._closed

    def post(self, item) -> None:
        """Hand ``item`` to the bridge's thread, where it is emitted as
        ``event``. Safe to call from any thread, and after ``close()`` (the
        item is dropped)."""
        with self._lock:
            if self._closed:
                return
            try:
                self._queued.emit(item)
                return
            except RuntimeError:
                # The Qt object was deleted while a Runner thread was posting.
                self._closed = True
        self._bus.unsubscribe(self.post)

    def close(self) -> None:
        """Unsubscribe from the bus and drop items not delivered yet. Calling
        it again is harmless."""
        with self._lock:
            closed, self._closed = self._closed, True
        self._bus.unsubscribe(self.post)
        if not closed:
            with contextlib.suppress(RuntimeError):  # already deleted
                QtCore.QObject.disconnect(self._unsubscribe_on_delete)

    def _deliver(self, item):
        if self.closed:
            return
        self.event.emit(item)
        for event_type, signal in self._typed:
            if isinstance(item, event_type):
                signal.emit(item)
