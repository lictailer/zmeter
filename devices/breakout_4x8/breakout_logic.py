"""Worker/UI boundary and scan channels for the 4x8 breakout box.

Scan channels (registered label + channel, for example ``breakout_4x8_M1``):

* set/get ``M1``..``M4``: sm's rule, 0 floats, other integers wrap onto 1..8.
  The getter returns NaN for an unknown row or a row with several contacts.
* set/get ``config``: switch to / identify a saved configuration by number.
* get ``mask``: the full 32-bit relay mask, NaN when any row is unknown.

Nothing here sends a relay command except an explicit set, Apply, config
switch or float-all request.
"""
import math
import threading

from PyQt6 import QtCore

from .breakout_configs import ConfigBook
from .breakout_hardware import (
    BreakoutError, BreakoutHardware, BreakoutStopped, canonical_destination, row_destination, state_mask,
)


class BreakoutLogic(QtCore.QThread):
    sig_busy = QtCore.pyqtSignal(bool)
    sig_connected = QtCore.pyqtSignal(bool)
    sig_state = QtCore.pyqtSignal(object)      # tuple of four row masks or None
    sig_power = QtCore.pyqtSignal(int)
    sig_status = QtCore.pyqtSignal(str)
    sig_error = QtCore.pyqtSignal(str)
    sig_log = QtCore.pyqtSignal(str, str)      # level, message
    sig_scan_active = QtCore.pyqtSignal(bool)
    # A job started from the panel finished: its name and its value.
    sig_panel_job = QtCore.pyqtSignal(str, object)

    # A scan write and a panel click take turns; one relay change is short.
    OPERATION_WAIT_S = 10.0

    def __init__(self, hardware=None):
        super().__init__()
        self.hardware = hardware if hardware is not None else BreakoutHardware()
        self.stop_event = threading.Event()
        self._operation = threading.Lock()
        self._jobs = threading.Lock()
        self._job = None
        self._book_lock = threading.Lock()
        self._book = ConfigBook()
        self._book_path = ""
        self.scan_active = False

    # State --------------------------------------------------------------
    @property
    def connected(self):
        return self.hardware.connected

    @property
    def state(self):
        return self.hardware.state

    def is_busy(self):
        return self.isRunning() or self._operation.locked()

    @property
    def book(self):
        """The saved configuration table used by the ``config`` channel (a copy)."""
        with self._book_lock:
            return self._book.copy()

    @property
    def book_path(self):
        with self._book_lock:
            return self._book_path

    def publish_book(self, book, path=""):
        """Publish a saved configuration table. Refused while a scan runs."""
        if self.scan_active:
            raise BreakoutError("Configurations cannot be loaded or saved while a scan runs")
        with self._book_lock:
            self._book = book.copy()
            self._book_path = str(path)

    # Operations ---------------------------------------------------------
    def _call(self, operation, *args):
        if not self._operation.acquire(timeout=self.OPERATION_WAIT_S):
            raise BreakoutError("Another breakout box operation is active")
        self.sig_busy.emit(True)
        try:
            if not self.connected:
                raise BreakoutError("Connect the breakout box first")
            return operation(*args)
        except BreakoutError as exc:
            if not isinstance(exc, BreakoutStopped):
                self.sig_log.emit("error", str(exc))
            raise
        finally:
            self.sig_state.emit(self.hardware.state)  # Last known state, no extra I/O.
            self._operation.release()
            self.sig_busy.emit(False)

    def connect(self, address):
        with self._operation:
            self.hardware.connect(address, self.stop_event)
            state = self.hardware.state
            power = self.hardware.read_power()
        self.sig_state.emit(state)
        self.sig_power.emit(power)
        self.sig_connected.emit(True)
        self.sig_status.emit(f"Connected on {self.hardware.address} ({self.hardware.identity})")
        self.sig_log.emit("info", f"Connected on {self.hardware.address}, {self.hardware.identity}, "
                                  f"power ADC {power}; no relay command sent")
        return True

    def disconnect(self):
        if not self._operation.acquire(blocking=False):
            raise BreakoutError("Wait for the current breakout box operation before disconnecting")
        try:
            self.hardware.disconnect()
        finally:
            self._operation.release()
        self.sig_state.emit(self.hardware.state)
        self.sig_connected.emit(False)
        self.sig_status.emit("Disconnected; relays left as they were")
        self.sig_log.emit("info", "Disconnected; no relay command sent")

    def read_state(self):
        return self._call(self.hardware.read_state)

    def read_power(self):
        power = self._call(self.hardware.read_power)
        self.sig_power.emit(power)
        return power

    def write_row(self, row, value):
        return self._call(self.hardware.set_row, row, value, self.stop_event)

    def apply_mask(self, mask, description="Apply"):
        mask = self._call(self.hardware.write_mask, mask, self.stop_event)
        self.sig_log.emit("info", f"{description}: relays set to mask 0x{mask:08X}")
        return mask

    def switch_config(self, value):
        number = self._config_number(value)
        config = self.book.get(number)
        self.apply_mask(config.mask, f"Config {number} ({config.name})")
        return number

    def float_all(self):
        state = self._call(self.hardware.float_all)
        self.sig_log.emit("warning", "Float all: every relay opened on request")
        return state

    def _config_number(self, value):
        if isinstance(value, bool):
            raise ValueError("Configuration number must be a number")
        value = float(value)
        number = round(value) if math.isfinite(value) else None
        if number is None or abs(value - number) > 1e-9:
            raise ValueError(f"Configuration number must be an integer, got {value!r}")
        if number not in self.book.numbers():
            raise ValueError(f"No saved configuration number {number}; save it on the panel first")
        return number

    def _read_row(self, row):
        return row_destination(self.read_state()[row - 1])

    # Scan channels ------------------------------------------------------
    def set_M1(self, value): return self.write_row(1, value)
    def set_M2(self, value): return self.write_row(2, value)
    def set_M3(self, value): return self.write_row(3, value)
    def set_M4(self, value): return self.write_row(4, value)
    def get_M1(self): return self._read_row(1)
    def get_M2(self): return self._read_row(2)
    def get_M3(self): return self._read_row(3)
    def get_M4(self): return self._read_row(4)

    def set_config(self, value): return self.switch_config(value)

    def get_config(self):
        mask = state_mask(self.read_state())
        return math.nan if mask is None else self.book.number_for_mask(mask)

    def get_mask(self):
        mask = state_mask(self.read_state())
        return math.nan if mask is None else mask

    # Panel jobs ---------------------------------------------------------
    def submit(self, operation, *args):
        with self._jobs:
            if self.isRunning() or self._job is not None:
                self.sig_error.emit("Breakout box is busy")
                return False
            if not self.scan_active:  # a stop of the scan stays in force
                self.stop_event.clear()
            self._job = operation, args
            self.sig_busy.emit(True)
            self.start()
            return True

    def run(self):
        try:
            operation, args = self._job
            operation(*args)
            name, text = self._panel_job(operation, args)
            self.sig_panel_job.emit(name, text)
        except BreakoutStopped as exc:
            self.sig_status.emit(str(exc))
        except Exception as exc:
            self.sig_error.emit(str(exc))
        finally:
            with self._jobs:
                self._job = None
            self.sig_busy.emit(False)

    def _panel_job(self, operation, args):
        """The name and value of a finished panel job for the scan log."""
        if operation == self.switch_config:
            return "switch_config", f"{args[0]} ({self.book.get(args[0]).name})"
        if operation == self.apply_mask:
            return "set_relays", f"mask 0x{args[0]:08X}"
        return operation.__name__, None

    # Lifecycle ----------------------------------------------------------
    def force_stop(self):
        self.stop_event.set()
        self.sig_status.emit("Stop requested; the next relay command is refused")
        return True

    def stop_scan(self):
        if self.is_busy():
            raise BreakoutError("A breakout box panel operation is still active")
        self.stop_event.clear()
        self.scan_active = True
        self.sig_scan_active.emit(True)

    def start_scan(self):
        self.stop_event.clear()
        self.scan_active = False
        self.sig_scan_active.emit(False)

    def terminate_dev(self, wait_ms=3000):
        self.stop_event.set()
        if self.isRunning() and not self.wait(wait_ms):
            return False
        if not self._operation.acquire(timeout=wait_ms / 1000):
            return False
        try:
            self.hardware.disconnect()
        finally:
            self._operation.release()
        self.sig_connected.emit(False)
        return True


__all__ = ["BreakoutLogic", "canonical_destination"]
