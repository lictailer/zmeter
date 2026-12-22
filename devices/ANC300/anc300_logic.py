"""Counted stepper positions, scan channels and the worker for panel actions."""
import math
import threading
import time

from PyQt6 import QtCore

from .anc300_hardware import (
    MAX_STEP_VOLTAGE, SCANNER_AXES, STEPPER_AXES, Anc300Hardware,
    CommandRejected, check_frequency, check_voltage, number)

CHUNK_S = 0.2  # Longest stepping time between two Stop checks.
RATIO_RANGE = (0.1, 10.0)
STEPPER_MODES = ("gnd", "stp")
SCANNER_MODES = ("gnd", "inp")


class MotionStopped(RuntimeError):
    pass


def steps_to_target(position, target, ratio):
    """Whole steps (negative = down) that end closest to ``target``.

    One up step counts +1 and one down step counts -``ratio``. A tie goes to the
    higher position from both sides, so a target like 2.5 always gives the same step.
    """
    distance = round(target - position, 6)
    if distance >= 0:
        return math.floor(distance + 0.5)
    return -math.ceil(round(-distance / ratio, 6) - 0.5)


class Anc300Logic(QtCore.QThread):
    sig_busy = QtCore.pyqtSignal(bool)
    sig_connected = QtCore.pyqtSignal(bool)
    sig_scan_active = QtCore.pyqtSignal(bool)
    sig_position = QtCore.pyqtSignal(str, float)  # NaN = unknown
    sig_settings = QtCore.pyqtSignal(object, bool)  # settings, discard panel edits
    sig_log = QtCore.pyqtSignal(str, str)  # level, message

    def __init__(self, hardware=None):
        super().__init__()
        self.hardware = hardware if hardware is not None else Anc300Hardware()
        self.stop_event = threading.Event()
        self.positions = dict.fromkeys(STEPPER_AXES, 0.0)
        self.ratios = dict.fromkeys(STEPPER_AXES, 1.0)
        self._scan_active = False
        self._ready = {}  # channel -> step frequency, once checked in a scan
        self._operation = threading.Lock()
        self._jobs = threading.Lock()
        self._job = None

    # ---- scan channels ----------------------------------------------
    # Every set_/get_ method here is a scan channel; name helpers differently.
    def set_x(self, value): return self.move_to("x", value)
    def set_y(self, value): return self.move_to("y", value)
    def set_z(self, value): return self.move_to("z", value)
    def get_x(self): return self.positions["x"]
    def get_y(self): return self.positions["y"]
    def get_z(self): return self.positions["z"]

    def set_ground_all(self, value):
        if value != 1:
            raise ValueError("ground_all accepts only 1")
        self.ground_all()

    def set_enable_all(self, value):
        if value != 1:
            raise ValueError("enable_all accepts only 1")
        self.enable_all()

    # ---- state ------------------------------------------------------
    @property
    def connected(self):
        return self.hardware.connected

    @property
    def scan_active(self):
        return self._scan_active

    def is_busy(self):
        return self.isRunning() or self._job is not None or self._operation.locked()

    def _run_exclusive(self, operation, *args):
        if not self._operation.acquire(blocking=False):
            raise RuntimeError("Another ANC300 operation is active")
        try:
            if not self.connected:
                raise RuntimeError("Connect the ANC300 first")
            return operation(*args)
        finally:
            if not self._scan_active:
                self.stop_event.clear()  # In a scan, Stop holds until start_scan.
            self._operation.release()

    # ---- connection -------------------------------------------------
    def connect(self, address):
        """Open the port and read the settings. Positions start at 0."""
        with self._operation:
            if not self.connected:
                self.hardware.connect(address)
                try:
                    self._read_settings(discard_edits=True)
                except Exception:
                    self.hardware.disconnect()
                    raise
                self._end_scan()
                for channel in STEPPER_AXES:
                    self._store_position(channel, 0.0)
                self.sig_log.emit("INFO", f"Connected to {address}: {self.hardware.version}. "
                                          "No output changed; positions start at 0")
        self.sig_connected.emit(True)
        return True

    def disconnect(self):
        if not self._operation.acquire(blocking=False):
            raise RuntimeError("Wait for the current ANC300 operation before disconnecting")
        try:
            self.hardware.disconnect()
        finally:
            self._operation.release()
        self._end_scan()
        self.sig_connected.emit(False)
        self.sig_log.emit("INFO", "Disconnected; modes and outputs are unchanged")

    # ---- settings ---------------------------------------------------
    def _read_settings(self, discard_edits):
        settings = {}
        for axis in SCANNER_AXES:
            settings[axis] = {"mode": self._read(self.hardware.read_mode, axis),
                              "dc_input": self._read(self.hardware.read_dc_input, axis)}
        for axis in STEPPER_AXES.values():
            settings[axis] = {"mode": self._read(self.hardware.read_mode, axis),
                              "voltage": self._read(self.hardware.read_voltage, axis),
                              "frequency": self._read(self.hardware.read_frequency, axis)}
        self.sig_settings.emit(settings, discard_edits)
        return settings

    def _read(self, reader, axis):
        """Return None for a setting that the module in this slot does not have."""
        try:
            return reader(axis)
        except CommandRejected as exc:
            self.sig_log.emit("WARNING", f"Axis {axis}: {exc}. Check which module is in this slot")
            return None

    def sync_from_device(self):
        settings = self._run_exclusive(self._read_settings, True)
        self.sig_log.emit("INFO", "Settings read from the device")
        return settings

    def update_settings(self, changes):
        """Check every ``{axis: {setting: value}}`` change, send them, then read all back."""
        return self._run_exclusive(self._update_settings, changes)

    def _update_settings(self, changes):
        writes = []
        for axis, values in changes.items():
            try:
                writes += self._planned_writes(axis, dict(values))
            except ValueError as exc:
                raise ValueError(f"Nothing was sent. Axis {axis}: {exc}") from None
        try:
            for name, write, axis, value in writes:
                self._checkpoint()
                write(axis, value)
                self.sig_log.emit("INFO", f"Axis {axis}: {name} set to {value}")
        except Exception:
            self._show_actual_settings()
            raise
        return self._read_settings(discard_edits=True)

    def _planned_writes(self, axis, values):
        hardware, writes = self.hardware, []
        if axis in SCANNER_AXES:
            modes = SCANNER_MODES
            if "dc_input" in values:
                writes.append(("DC input", hardware.write_dc_input, axis, bool(values.pop("dc_input"))))
        elif axis in STEPPER_AXES.values():
            modes = STEPPER_MODES
            if "voltage" in values:
                writes.append(("step voltage", hardware.write_voltage, axis, check_voltage(values.pop("voltage"))))
            if "frequency" in values:
                writes.append(("frequency", hardware.write_frequency, axis,
                               check_frequency(values.pop("frequency"))))
        else:
            raise ValueError("unknown axis")
        if "mode" in values:
            mode = values.pop("mode")
            if mode not in modes:
                raise ValueError(f"mode {mode!r} is not one of {', '.join(modes)}")
            write = ("mode", hardware.write_mode, axis, mode)
            # The DC input can only be switched while the axis is in inp mode.
            writes.insert(0, write) if mode == "inp" else writes.append(write)
        if values:
            raise ValueError(f"unknown settings {sorted(values)}")
        return writes

    def _show_actual_settings(self):
        """After a failure, show what the device really has without hiding that failure."""
        try:
            self._read_settings(discard_edits=False)
        except Exception as exc:
            self.sig_log.emit("ERROR", f"Could not read the settings back: {exc}")

    def enable_all(self):
        """Steppers to stp, scanners to inp with the DC input on."""
        self._run_exclusive(self._enable_all)

    def _enable_all(self):
        try:
            for axis in STEPPER_AXES.values():
                self._checkpoint()
                self.hardware.write_mode(axis, "stp")
            for axis in SCANNER_AXES:
                self._checkpoint()
                self.hardware.write_mode(axis, "inp")
                self.hardware.write_dc_input(axis, True)
        except Exception:
            self._show_actual_settings()
            raise
        self._read_settings(discard_edits=False)
        self.sig_log.emit("INFO", "All axes enabled")

    def ground_all(self):
        """Every axis to gnd. One failing axis does not keep the others from grounding."""
        self._run_exclusive(self._ground_all)

    def _ground_all(self):
        failures = []
        for axis in (*STEPPER_AXES.values(), *SCANNER_AXES):
            try:
                self.hardware.write_mode(axis, "gnd")
            except Exception as exc:
                failures.append(f"axis {axis}: {exc}")
        self._ready.clear()
        if failures:
            self._show_actual_settings()
            raise RuntimeError("Not every axis was grounded; " + "; ".join(failures))
        self._read_settings(discard_edits=False)
        self.sig_log.emit("INFO", "All axes grounded")

    def change_ratio(self, channel, ratio):
        """Size of one down step relative to one up step."""
        ratio = number(ratio, "Down/up step ratio")
        if not RATIO_RANGE[0] <= ratio <= RATIO_RANGE[1]:
            raise ValueError(f"Down/up step ratio must be from {RATIO_RANGE[0]:g} to {RATIO_RANGE[1]:g}")
        self.ratios[channel] = ratio

    # ---- motion -----------------------------------------------------
    def _store_position(self, channel, position):
        self.positions[channel] = position
        self.sig_position.emit(channel, position)

    def zero_position(self, channel):
        self._run_exclusive(self._store_position, channel, 0.0)
        self.sig_log.emit("INFO", f"{channel} position set to 0")

    def move_to(self, channel, target):
        """Go to an absolute counted position and return the position reached."""
        target = number(target, f"{channel} target")
        return self._run_exclusive(self._move, channel, target, None)

    def step_by(self, channel, steps):
        """Send exactly ``steps`` steps; negative steps go down."""
        return self._run_exclusive(self._move, channel, None, int(steps))

    def _move(self, channel, target, steps):
        self._checkpoint()
        if math.isnan(self.positions[channel]):
            raise RuntimeError(f"The {channel} position is unknown after a lost answer. "
                               "Check the positioner, then press Set zero")
        ratio = self.ratios[channel]
        if steps is None:
            steps = steps_to_target(self.positions[channel], target, ratio)
        if steps == 0:
            return self.positions[channel]
        axis = STEPPER_AXES[channel]
        frequency = self._ready.get(channel) or self._check_ready(channel, axis)
        chunk = max(1, int(frequency * CHUNK_S))
        direction = 1 if steps > 0 else -1
        remaining = abs(steps)
        while remaining:
            self._checkpoint()
            count = min(chunk, remaining)
            try:
                self.hardware.step(axis, direction * count, frequency)
            except CommandRejected as exc:
                self._ready.clear()
                raise RuntimeError(f"{channel} (axis {axis}) did not step; is it still in stp mode? {exc}") from exc
            except Exception:
                self._store_position(channel, math.nan)
                raise
            remaining -= count
            moved = count if direction > 0 else -count * ratio
            self._store_position(channel, round(self.positions[channel] + moved, 6))
        return self.positions[channel]

    def _check_ready(self, channel, axis):
        """Read mode, voltage and frequency before moving; once per axis during a scan."""
        mode = self.hardware.read_mode(axis)
        if mode != "stp":
            raise RuntimeError(f"{channel} (axis {axis}) is in {mode} mode; enable it before moving")
        voltage = self.hardware.read_voltage(axis)
        if voltage > MAX_STEP_VOLTAGE:
            raise RuntimeError(f"{channel} (axis {axis}) step voltage is {voltage:g} V, above the "
                               f"{MAX_STEP_VOLTAGE:g} V limit; lower it before moving")
        frequency = self.hardware.read_frequency(axis)
        if frequency <= 0:
            raise RuntimeError(f"{channel} (axis {axis}) step frequency is {frequency:g} Hz")
        if self._scan_active:
            self._ready[channel] = frequency
        return frequency

    def _checkpoint(self):
        if self.stop_event.is_set():
            raise MotionStopped("ANC300 stopped; the counted position is still valid")

    # ---- panel worker -----------------------------------------------
    def submit(self, operation, *args):
        """Run one panel action in the worker thread."""
        with self._jobs:
            if self._scan_active:
                self.sig_log.emit("WARNING", "Not available while a scan uses the ANC300")
                return False
            if self.is_busy():
                self.sig_log.emit("WARNING", "The ANC300 is busy")
                return False
            self.stop_event.clear()
            self._job = operation, args
        self.sig_busy.emit(True)
        self.start()
        return True

    def run(self):
        operation, args = self._job
        try:
            operation(*args)
        except MotionStopped as exc:
            self.sig_log.emit("WARNING", str(exc))
        except Exception as exc:
            self.sig_log.emit("ERROR", str(exc))
        finally:
            self._job = None

    # ---- lifecycle --------------------------------------------------
    def stop_motion(self):
        """Panel Stop: only for something that is running, so it cannot block a later move."""
        if self._scan_active or self.is_busy():
            self.stop_event.set()

    def force_stop(self):
        """Stop after the running chunk (at most about 0.2 s)."""
        self.stop_event.set()
        return True

    def stop_scan(self):
        """Before a scan: refuse panel actions and wait briefly for a running one."""
        with self._jobs:
            was_active, self._scan_active = self._scan_active, True
        deadline = time.monotonic() + 2 * CHUNK_S
        while self.is_busy():
            if time.monotonic() > deadline:
                self._scan_active = was_active
                raise RuntimeError("An ANC300 operation is still active")
            time.sleep(0.01)
        self._ready.clear()
        self.stop_event.clear()
        self.sig_scan_active.emit(True)

    def start_scan(self):
        """After a scan: accept panel actions again."""
        self.stop_event.clear()
        self._end_scan()

    def _end_scan(self):
        self._scan_active = False
        self._ready.clear()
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
