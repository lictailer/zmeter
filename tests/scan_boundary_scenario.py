"""Scan boundaries on a worker thread beside a busy GUI thread, for
``tests/test_scan_boundary_deadlock.py`` (run as a script, in a subprocess).

A real ``DeviceManager``, ``ManagerSessionHost`` and ``Session`` with fake
old-style panels; no instrument is opened. The panels' ``stop_scan`` and
``start_scan`` have the shape of the real ones (sr860, sr830, nidaq, ni6423,
hp34401a, tlpm, andor): one step is handed to the GUI thread with a blocking
queued call, then the logic is given time to become quiet.

While a worker thread stops and restarts the devices, as ``Scan`` does at the
start and the end of a scan, the GUI thread keeps using the manager: the
Session host's panel watch (at 1 ms instead of 1 s) and a second timer that
calls the manager directly. If any of those waits for a lock that the worker
holds during a device callback, the worker's blocking call to the GUI thread
never returns and the process hangs. The watchdog then prints every thread's
stack and exits with an error.

Prints ``scan boundary scenario ok`` when every boundary finished.
"""

from __future__ import annotations

import faulthandler
import os
import sys
import time

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PyQt6 import QtCore, QtWidgets

from core.device_management.manager import DeviceManager
from core.device_management.models import DriverConfigSpec
from core.device_management.registry import DriverRegistration, DriverRegistry
from core.device_management.session_host import ManagerSessionHost
from core.shared_runtime import RuntimeServices
from zcore.device_config import DeviceConfig, DeviceEntry
from zcore.events import EventBus
from zcore.session import Session

DEVICES = ("first", "second", "third")
BOUNDARIES = 20
QUIESCE_S = 0.01
WATCHDOG_S = 20


class Panel(QtWidgets.QWidget):
    """An old-style device panel with the real panels' scan boundary."""

    def __init__(self):
        super().__init__()
        self.connected = False
        self.scan_active = False

    def _on_owner(self, slot_name: str) -> None:
        if QtCore.QThread.currentThread() != self.thread():
            QtCore.QMetaObject.invokeMethod(
                self,
                slot_name,
                QtCore.Qt.ConnectionType.BlockingQueuedConnection,
            )
        else:
            getattr(self, slot_name)()

    def stop_scan(self) -> bool:
        self._on_owner("_stop_scan_on_owner")
        time.sleep(QUIESCE_S)  # logic.prepare_scan(timeout)
        return True

    @QtCore.pyqtSlot()
    def _stop_scan_on_owner(self) -> None:
        self.scan_active = True

    def start_scan(self) -> bool:
        self._on_owner("_start_scan_on_owner")
        return True

    @QtCore.pyqtSlot()
    def _start_scan_on_owner(self) -> None:
        self.scan_active = False


def registration() -> DriverRegistration:
    return DriverRegistration(
        config_spec=DriverConfigSpec(driver_id="old_style", connection_fields={}),
        factory=Panel,
        terminate=lambda _panel: None,
        startup_connect=lambda _panel, _connection, _timeout_ms: True,
        disconnect=lambda _panel: None,
        stop_scan=lambda panel: panel.stop_scan(),
        start_scan=lambda panel: panel.start_scan(),
        is_busy=lambda panel: panel.scan_active,
        is_connected=lambda panel: panel.connected,
    )


class Boundary(QtCore.QThread):
    """What ``Scan`` runs on its boundary worker: stop the scan's devices
    before the scan, restart them after it."""

    def __init__(self, manager: DeviceManager):
        super().__init__()
        self.manager = manager
        self.reports = []

    def run(self) -> None:
        self.reports.append(self.manager.stop_for_scan(DEVICES))
        self.reports.append(self.manager.start_after_scan(DEVICES))


def main() -> int:
    faulthandler.dump_traceback_later(WATCHDOG_S, exit=True)
    app = QtWidgets.QApplication([])
    services = RuntimeServices()
    manager = DeviceManager(DriverRegistry((registration(),)), services)
    bus = EventBus()
    host = ManagerSessionHost(manager, bus=bus)
    session = Session(host, bus=bus)
    session.replace(
        DeviceConfig(
            devices=tuple(DeviceEntry(name=name, driver="old_style") for name in DEVICES)
        )
    )
    panels = [manager.device_instance(name) for name in DEVICES]
    host.watch(session.observe, interval_ms=1)
    session.freeze()

    gui_calls = 0

    def use_manager_on_gui_thread() -> None:
        # What the GUI thread may do at any moment of a scan boundary.
        nonlocal gui_calls
        manager.snapshot()
        manager.operation_blockers()
        for name, panel in zip(DEVICES, panels):
            manager.device_instance(name)
            manager.device_connected(name)
            # A panel connect or disconnect: the watch reports the change.
            panel.connected = not panel.connected
        manager.reserve_activity("gui", "scenario").release()
        with manager.session_call():
            pass
        gui_calls += 1

    gui_timer = QtCore.QTimer()
    gui_timer.setInterval(0)
    gui_timer.timeout.connect(use_manager_on_gui_thread)
    gui_timer.start()

    for _ in range(BOUNDARIES):
        boundary = Boundary(manager)
        boundary.start()
        while boundary.isRunning():
            app.processEvents()
        boundary.wait()
        if len(boundary.reports) != 2 or not all(r.succeeded for r in boundary.reports):
            print(f"a scan boundary failed: {boundary.reports}", file=sys.stderr)
            return 1

    gui_timer.stop()
    host.stop_watching()
    faulthandler.cancel_dump_traceback_later()
    if gui_calls < BOUNDARIES:
        print(f"the GUI thread ran only {gui_calls} time(s)", file=sys.stderr)
        return 1
    report = manager.teardown_all()
    services.shutdown()
    if not report.succeeded:
        print(f"teardown failed: {report}", file=sys.stderr)
        return 1
    print("scan boundary scenario ok")
    return 0


if __name__ == "__main__":
    sys.exit(main())
