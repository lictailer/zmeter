from PyQt6 import QtCore
from .keithley24xx_hardware import Keithly24xxHardware
from core.shared_runtime.visa import VisaRuntime
import numpy as np
import threading
import time
import re


class Keithley24xxLogic(QtCore.QThread):
    sig_new_read = QtCore.pyqtSignal(object)
    sig_on_off = QtCore.pyqtSignal(object)
    sig_last_set = QtCore.pyqtSignal(object)
    sig_nplc = QtCore.pyqtSignal(object)
    sig_error = QtCore.pyqtSignal(str)
    # A job started from the panel finished: its name and its value(s).
    sig_panel_job = QtCore.pyqtSignal(str, object)

    def __init__(self, visa_runtime: VisaRuntime | None = None):
        QtCore.QThread.__init__(self)
        self.visa_runtime = visa_runtime or VisaRuntime()
        self.k24xxHardware = Keithly24xxHardware(self.visa_runtime)
        self.addr = ""
        self.next_pos = 0
        self.reset_flags()
        self.ramp_rate = 1 # V/s
        # Number of update points sent to the instrument per second
        self.points_per_sec: float = 100.0  # default 100 points / s

        # Derived quantities
        self.step_time: float = 1 / self.points_per_sec  # wait time between updates
        self.force_stop = False
        self._ramp_active = False
        # One ramp at a time: one of the scan and one from the panel wait for
        # each other. A stop also ends the ramps still waiting for their turn.
        self._ramp_lock = threading.Lock()
        self._stop_requests = 0

    def reset_flags(self):
        self.do_volt = False
        self.do_curr = False
        self.do_read = False
        self.do_connect = False
        self.do_close = False
        self.do_reset = False
        self.do_set_nplc = False

    def initialize(self, addr):
        self.force_stop = False
        self.k24xxHardware.initialize(addr)
        if self.k24xxHardware.is_sourcing_voltage():
            # Selecting the function switches the output off and on.
            self.k24xxHardware.send_compliance()
            self.sour = 'volt'
        else:
            self.sour_func_to_volt()
        self.sens_func_to_curr()
        try:
            self.refresh_measurement_nplc()
        except Exception as exc:
            # NPLC readback should not turn an otherwise successful connection
            # into a failed connection.
            self.sig_error.emit(f"Could not read NPLC after connecting: {exc}")
    # ---------------------------- sour ----------------------------

    def sour_func_to_volt(self):
        self.k24xxHardware.set_sour_func_to_volt()
        self.sour = 'volt'

    def sour_func_to_curr(self):
        self.k24xxHardware.set_sour_func_to_curr()
        self.sour = 'curr'
    # ---------------------------- sens ----------------------------

    def sens_func_to_volt(self):
        self.k24xxHardware.set_sens_func_to_volt()
        self.sens = 'volt'

    def sens_func_to_curr(self):
        self.k24xxHardware.set_sens_func_to_curr()
        self.sens = 'curr'

    def configure_compliance(self, *, current_a=None, voltage_v=None):
        """New compliance values, sent now when the instrument is connected."""
        hardware = self.k24xxHardware
        if current_a is not None:
            hardware.current_compliance_a = float(current_a)
        if voltage_v is not None:
            hardware.voltage_compliance_v = float(voltage_v)
        if hardware.inst is not None:
            hardware.send_compliance()
    # ---------------------------- set ----------------------------

    def set_direct_source_voltage(self, val):
        if self.sour != 'volt':
            return
        self.k24xxHardware.set_sour_volt_to(val)
        self.sig_last_set.emit(val)

    def set_ramp_source_voltage(self, val):
        if self.sour != 'volt':
            return
        self.ramp_voltage_to(val)


    def set_source_current(self, val):
        if self.sour != 'curr':
            return
        self.k24xxHardware.set_sour_curr_to(val)
        self.sig_last_set.emit(val)
    # ---------------------------- read ----------------------------

    def read(self):
        raw = self.k24xxHardware.read()
        try:
            val = float(raw)
        except ValueError:
            # If the response is not purely numeric, treat it as invalid and give caller a chance
            # to handle the exception.
            print(f"Warning: non-numeric instrument response: {raw!r}")
            raise
        self.sig_new_read.emit(val)
        return val
    
    def get_voltage(self):
        with self.k24xxHardware.io_lock:
            self.sens_func_to_volt()
            return self.read()

    def get_current(self):
        with self.k24xxHardware.io_lock:
            self.sens_func_to_curr()
            return self.read()

    def configure_measurement_nplc(self, value):
        """Program and publish the shared voltage/current NPLC setting."""
        readback = self.k24xxHardware.set_measurement_nplc(value)
        self.sig_nplc.emit(readback)
        return readback

    def refresh_measurement_nplc(self):
        """Read and publish the instrument's voltage/current NPLC values."""
        readback = self.k24xxHardware.get_measurement_nplc()
        self.sig_nplc.emit(readback)
        return readback

    # --------------------------------------------------------------

    def close(self):
        self.k24xxHardware.close()

    def request_force_stop(self):
        """Stop the ramp in progress at its next step, and the ones waiting."""
        self._stop_requests += 1
        if self._ramp_active:
            self.force_stop = True

    def ramp_voltage_to(self, val):
        """Ramp the source voltage to *val* at the user-defined ``self.ramp_rate``.

        The function uses the user-selectable update cadence ``self.points_per_sec``
        (default 100 points/s). The corresponding time step is
        ``self.step_time = 1 / self.points_per_sec``. The voltage increment
        for each step is chosen to honour the selected ramp rate, guaranteeing
        an average slew rate close to ``self.ramp_rate`` volts per second
        (barring VISA/USB overhead).
        """
        requests = self._stop_requests
        with self._ramp_lock:
            if self._stop_requests == requests:
                self._ramp_voltage_to(val)

    def _ramp_voltage_to(self, val):
        self._ramp_active = True
        try:
            change_back_to_curr = (self.sens == 'curr')
            try:
                start_v = self.get_voltage()
            except ValueError as exc:
                if change_back_to_curr:
                    self.sens_func_to_curr()
                # A ramp from an assumed 0 V would start with a jump.
                raise RuntimeError(
                    "the present voltage could not be read; the output was not changed"
                ) from exc
            # Nothing to do if we are already (very) close to the target voltage
            if np.isclose(start_v, val, atol=1e-9):
                if change_back_to_curr:
                    self.sens_func_to_curr()
                return
            # Cadence controlled by ``self.points_per_sec``
            step_time = self.step_time  # seconds between updates
            direction = 1 if val >= start_v else -1
            step_size = direction * abs(self.ramp_rate) * step_time  # V per step
            # Ensure we make progress (ramp_rate could be very small)
            if step_size == 0:
                step_size = direction * 1e-6  # 1 uV minimum step
            current_v = start_v
            step_counter = 0  # Counter to track steps for current reading
            self.get_current()
            while (direction == 1 and current_v < val) or (direction == -1 and current_v > val):
                if self.force_stop:
                    # One-shot stop: consume the request and stop this active ramp only.
                    self.force_stop = False
                    break
                # Move to the next intermediate voltage, but do not overshoot
                next_v = current_v + step_size
                if (direction == 1 and next_v > val) or (direction == -1 and next_v < val):
                    next_v = val
                self.set_direct_source_voltage(next_v)
                # Wait the fixed time interval to respect the desired ramp rate
                time.sleep(step_time)
                current_v = next_v
                # Read current every 10 points
                step_counter += 1
                if step_counter % 10 == 0:
                    try:
                        self.read()
                    except ValueError:
                        pass
            self.read()
            # Restore sensing mode if it was changed at the beginning
            if not change_back_to_curr:
                self.sens_func_to_volt()
        finally:
            # Never let force_stop latch into future scan writes.
            self.force_stop = False
            self._ramp_active = False

    def update_next_func(self, fn):
        self.next_func = fn

    def update_next_pos(self, val):
        self.next_pos = val
        
    def reset(self):
        self.k24xxHardware.reset()
        try:
            self.refresh_measurement_nplc()
        except Exception as exc:
            self.sig_error.emit(f"Could not read NPLC after reset: {exc}")

    def update_points_per_sec(self, pps: float):
        """Update the number of points sent to the instrument per second.

        Parameters
        ----------
        pps : float
            Desired update frequency in points per second. Must be > 0.
        """
        if pps <= 0:
            raise ValueError("Points per second must be positive")

        self.points_per_sec = float(pps)
        self.step_time = 1.0 / self.points_per_sec

    def run(self):
        if self.do_volt:
            # Source voltage then automatically read current
            try:
                self.ramp_voltage_to(self.next_pos)
            except RuntimeError as exc:
                self.sig_error.emit(f"Could not set {self.next_pos:g} V: {exc}")
                self.reset_flags()
                return
            self.sig_panel_job.emit("set_voltage", f"{self.next_pos:g} V")
            try:
                self.get_current()  # emits signal for UI
            except ValueError:
                pass  # ignore non-numeric response
        elif self.do_curr:
            # Source current then automatically read voltage
            self.set_source_current(self.next_pos)
            self.sig_panel_job.emit("set_current", f"{self.next_pos:g} A")
            try:
                self.get_voltage()  # emits signal for UI
            except ValueError:
                pass
            finally:
                # Restore sensing to current so subsequent operations behave as expected
                self.sens_func_to_curr()
        elif self.do_read:
            self.read()
        elif self.do_connect:
            self.initialize(self.addr)
            self.sig_on_off.emit(True)
        elif self.do_close:
            self.close()
            self.sig_on_off.emit(False)
        elif self.do_reset:
            self.reset()
            self.sig_panel_job.emit("reset", None)
        elif self.do_set_nplc:
            try:
                self.configure_measurement_nplc(self.requested_nplc)
                self.sig_panel_job.emit("set_NPLC", self.requested_nplc)
            except Exception as exc:
                self.sig_error.emit(f"Could not set NPLC: {exc}")
        self.reset_flags()

# Direct hardware demonstration entry point intentionally removed.
