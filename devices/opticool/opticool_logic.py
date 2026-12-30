from PyQt6 import QtCore
from .opticool_hardware import OptiCool_Hardware
import time
import numpy as np


# A stable wait finishes when the reading is this close to the target and the
# OptiCool has reported a settled status for HOLD_TIME_S without a break.
FIELD_TOLERANCE_T = 0.002
TEMPERATURE_TOLERANCE_K = 0.05
TEMPERATURE_TOLERANCE_FRACTION = 0.005  # used when larger than the value above
HOLD_TIME_S = 1.0
# Settled away from the target for this long means the setpoint was not taken.
WRONG_VALUE_TIMEOUT_S = 60.0


class OptiCool_Logic(QtCore.QThread):

    # Read-only getters recorded by setup capture at scan start and end.
    # Labs can add or remove names in lab_context/snapshot_channels.json.
    SNAPSHOT_GETTERS = (
        "temperature",
        "field",
    )

    sig_last_temperature = QtCore.pyqtSignal(object)
    sig_last_field = QtCore.pyqtSignal(object)
    sig_setting_temperature = QtCore.pyqtSignal(object)
    sig_setting_field = QtCore.pyqtSignal(object)
    sig_status = QtCore.pyqtSignal(object)
    # A job started from the panel finished: its name and its value(s).
    sig_panel_job = QtCore.pyqtSignal(str, object)
    sig_is_connected = QtCore.pyqtSignal(object)

    def __init__(self):
        super().__init__()
        self.hardware = OptiCool_Hardware()
        self.job = ""
        self.setpoint_temperature = 0.0
        self.setpoint_tesla = 0.0
        self.is_connected = False
        self.abort_stable_wait_requested = False
        self.current_wait_mode = None

    def _ensure_connected(self):
        if not self.is_connected:
            raise RuntimeError("OptiCool is not connected.")

    def connect(self):
        if self.is_connected:
            self.sig_is_connected.emit(f"Connecting Status: {self.is_connected}")
            self.sig_status.emit("Already connected.")
            return

        try:
            self.is_connected = bool(self.hardware.connect_hardware())
        except Exception as exc:
            self.is_connected = False
            self.sig_status.emit(f"Connection failed: {exc}")

        self.sig_is_connected.emit(f"Connecting Status: {self.is_connected}")
        if self.is_connected:
            self.sig_status.emit("Connection successful.")
        else:
            self.sig_status.emit("Connection failed.")

    def disconnect(self):
        if not self.is_connected:
            self.sig_is_connected.emit(f"Connecting Status: {self.is_connected}")
            self.sig_status.emit("Already disconnected.")
            return

        try:
            self.hardware.disconnect()
            self.is_connected = False
            self.sig_is_connected.emit(f"Connecting Status: {self.is_connected}")
            self.sig_status.emit("Disconnected.")
        except Exception as exc:
            self.sig_status.emit(f"Disconnect failed: {exc}")

    def request_abort_stable_wait(self):
        if self.current_wait_mode is None:
            self.sig_status.emit("No active stable wait to abort.")
            return
        self.abort_stable_wait_requested = True
        self.sig_status.emit(
            f"Abort requested for {self.current_wait_mode} stable wait."
        )

    def set_temperature(self, target_k):
        self._ensure_connected()
        target_k = float(target_k)
        self.sig_status.emit(f"Requested temperature setpoint: {target_k:.5f} K")
        self.sig_setting_temperature.emit("setting...")
        self.hardware.set_temperature(target_k)
        self.get_temperature()

    def set_temperature_stable(self, target_k):
        self._ensure_connected()
        target_k = float(target_k)
        self.abort_stable_wait_requested = False
        self.current_wait_mode = "temperature"
        self.set_temperature(target_k)
        self.sig_status.emit(
            f"Waiting for temperature to stabilize at {target_k:.5f} K..."
        )
        wait_start = time.monotonic()
        read_arr = np.zeros(50)
        tolerance_k = max(
            TEMPERATURE_TOLERANCE_K, TEMPERATURE_TOLERANCE_FRACTION * abs(target_k)
        )
        near_since = away_since = None
        try:
            while True:
                [status, val, temperature_status_string] = self.hardware.get_temperature()
                self.sig_last_temperature.emit(val)
                read_arr[-1] = val
                read_arr[0:-1] = read_arr[1::]

                if self.abort_stable_wait_requested:
                    elapsed_s = time.monotonic() - wait_start
                    self.sig_status.emit(
                        "Temperature stable wait aborted after "
                        f"{elapsed_s:.1f} s. Target remains {target_k:.5f} K."
                    )
                    break

                now = time.monotonic()
                near = abs(val - target_k) <= tolerance_k
                stable = temperature_status_string == "Stable"
                near_since = (near_since or now) if stable and near else None
                away_since = (away_since or now) if stable and not near else None

                if near_since is not None and now - near_since >= HOLD_TIME_S:
                    elapsed_s = time.monotonic() - wait_start
                    self.sig_status.emit(
                        "Temperature stable reached at "
                        f"{val:.5f} K in {elapsed_s:.1f} s."
                    )
                    break
                elif near and np.std(read_arr) < 0.0001:
                    elapsed_s = time.monotonic() - wait_start
                    self.sig_status.emit(
                        "Temperature considered stable by std threshold in "
                        f"{elapsed_s:.1f} s."
                    )
                    break
                elif away_since is not None and now - away_since >= WRONG_VALUE_TIMEOUT_S:
                    raise RuntimeError(
                        f"Temperature is stable at {val:.5f} K, "
                        f"not at the target {target_k:.5f} K."
                    )
                time.sleep(0.1)
        finally:
            self.abort_stable_wait_requested = False
            self.current_wait_mode = None

    def get_temperature(self):
        self._ensure_connected()
        [status, val, temperature_status] = self.hardware.get_temperature()
        self.sig_last_temperature.emit(val)
        self.sig_status.emit(f"Temperature readback: {val:.5f} K ({temperature_status})")
        return val

    def set_field(self, target_t):
        self._ensure_connected()
        target_t = float(target_t)
        self.sig_status.emit(f"Requested field setpoint: {target_t:.6f} T")
        self.sig_setting_field.emit("setting...")
        self.hardware.set_field(target_t * 10000)

    def set_field_stable(self, target_t):
        self._ensure_connected()
        target_t = float(target_t)
        self.abort_stable_wait_requested = False
        self.current_wait_mode = "field"
        self.set_field(target_t)
        self.sig_status.emit(f"Waiting for field to stabilize at {target_t:.6f} T...")
        wait_start = time.monotonic()
        near_since = away_since = None
        try:
            while True:
                [status, val, field_status_string] = self.hardware.get_field()
                self.sig_last_field.emit(val)

                if self.abort_stable_wait_requested:
                    elapsed_s = time.monotonic() - wait_start
                    self.sig_status.emit(
                        "Field stable wait aborted after "
                        f"{elapsed_s:.1f} s. Target remains {target_t:.6f} T."
                    )
                    break

                now = time.monotonic()
                near = abs(val / 10000 - target_t) <= FIELD_TOLERANCE_T
                holding = field_status_string == "Holding"
                near_since = (near_since or now) if holding and near else None
                away_since = (away_since or now) if holding and not near else None

                if near_since is not None and now - near_since >= HOLD_TIME_S:
                    elapsed_s = time.monotonic() - wait_start
                    self.sig_status.emit(
                        "Field stable reached at "
                        f"{val/10000:.6f} T in {elapsed_s:.1f} s."
                    )
                    break
                elif away_since is not None and now - away_since >= WRONG_VALUE_TIMEOUT_S:
                    raise RuntimeError(
                        f"Field is holding at {val/10000:.6f} T, "
                        f"not at the target {target_t:.6f} T."
                    )
                time.sleep(0.01)
        finally:
            self.abort_stable_wait_requested = False
            self.current_wait_mode = None

    def get_field(self):
        self._ensure_connected()
        [status, val, field_status] = self.hardware.get_field()
        self.sig_last_field.emit(val)
        self.sig_status.emit(f"Field readback: {val/10000:.6f} T ({field_status})")
        return val / 10000

    def run(self):
        try:
            if self.job == "connect":
                self.connect()

            elif self.job == "disconnect":
                self.disconnect()

            elif self.job == "set_temperature":
                self.set_temperature(self.setpoint_temperature)

            elif self.job == "set_temperature_stable":
                self.set_temperature_stable(self.setpoint_temperature)

            elif self.job == "set_field":
                self.set_field(self.setpoint_tesla)

            elif self.job == "set_field_stable":
                self.set_field_stable(self.setpoint_tesla)

            elif self.job == "get_temperature":
                self.get_temperature()

            elif self.job == "get_field":
                self.get_field()

            if self.job.startswith("set_temperature"):
                self.sig_panel_job.emit("set_temperature", f"{self.setpoint_temperature:g} K")
            elif self.job.startswith("set_field"):
                self.sig_panel_job.emit("set_field", f"{self.setpoint_tesla:g} T")
        except Exception as exc:
            self.sig_status.emit(f"OptiCool error: {exc}")
        finally:
            self.job = ""


if __name__ == "__main__":
    o = OptiCool_Logic()
    o.connect()
    o.setpoint_tesla = 1e-3
    o.set_field(o.setpoint_tesla)
    # o.setpoint_temperature = 1.55
    # o.set_temperature(o.setpoint_temperature)
