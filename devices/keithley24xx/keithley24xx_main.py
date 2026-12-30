from PyQt6 import QtWidgets, uic, QtCore
import sys
from pathlib import Path

from .keithley24xx_logic import Keithley24xxLogic
import numpy as np
import pyqtgraph as pg
import time

from core.shared_runtime.visa import VisaRuntime
from core.shared_runtime.visa_qt import VisaResourceRefresh
from zui.panel_changes import change_text, forward_panel_jobs
from zui.panel_settings import PanelSetting, PanelSettingsBox

DEFAULT_RAMP_RATE_V_PER_S = 1.0


class Keithley24xx(QtWidgets.QWidget):
    # A setting was changed from this panel (see zui.panel_changes).
    panel_changed = QtCore.pyqtSignal(str)
    _sig_scan_active = QtCore.pyqtSignal(bool)

    def __init__(self, visa_runtime: VisaRuntime | None = None):
        super(Keithley24xx, self).__init__()
        uic.loadUi(str(Path(__file__).with_name("keithley24xx.ui")), self)
        self.visa_runtime = visa_runtime or VisaRuntime()
        self.logic = Keithley24xxLogic(self.visa_runtime)
        self.connect_sig_slot()
        self.is_connected = False
        self._scan_active = False
        self.visa_refresh = VisaResourceRefresh(
            self.visa_runtime, self.address_cb, self
        )
        self.ramp_rate.setMinimum(0.01)  # a ramp cannot be switched off
        self.settings_box = PanelSettingsBox(self, (
            PanelSetting(
                "current_compliance", "Current compliance", "A", 1e-5, 1e-9, 1.05,
                lambda value: self.logic.configure_compliance(current_a=value),
                "Highest current while the instrument sources voltage.",
            ),
            PanelSetting(
                "voltage_compliance", "Voltage compliance", "V", 200.0, 2e-4, 1100.0,
                lambda value: self.logic.configure_compliance(voltage_v=value),
                "Highest voltage while the instrument sources current.",
            ),
            PanelSetting(
                "ramp_updates", "Ramp steps per second", "1/s", 100.0, 5.0, 1000.0,
                self.logic.update_points_per_sec,
                "One ramp step is the ramp rate divided by this number.",
            ),
        ))
        self.layout().addWidget(self.settings_box)
        self._saved = None
        self._use_ramp_rate(DEFAULT_RAMP_RATE_V_PER_S)

    def use_saved_settings(self, group):
        """The Device Manager gives the place where this device's settings are
        saved."""
        self.settings_box.use(group)
        self._saved = group
        rate = group.get("ramp_rate", DEFAULT_RAMP_RATE_V_PER_S)
        low, high = self.ramp_rate.minimum(), self.ramp_rate.maximum()
        if isinstance(rate, (int, float)) and low <= rate <= high:
            self._use_ramp_rate(float(rate))

    def _use_ramp_rate(self, rate):
        self.ramp_rate.setValue(rate)
        self.ramp_rate_label.setText(f"Current ramp rate: {rate:.2e} V/s")
        self.logic.ramp_rate = rate

    def connect_visa(self, addr):
        if self.is_connected:
            print("device already connected")
            return
        self.logic.addr = addr
        self.logic.do_connect = True
        self.logic.start()
        self.address_cb.setCurrentText(addr)

    def connect_sig_slot(self):
        self.connect_btn.clicked.connect(self.when_connect_clicked)
        self.disconnect_btn.clicked.connect(self.when_close_clicked)
        self.sour_func_cb.currentTextChanged.connect(self.update_sour_func)
        self.sens_func_cb.currentTextChanged.connect(self.update_sens_func)
        self.go_btn.clicked.connect(self.when_go_button_clicked)
        self.read_btn.clicked.connect(self.when_read_clicked)
        self.stop_btn.clicked.connect(self.force_stop)
        self.reset_btn.clicked.connect(self.reset)
        self.ramp_rate_pb.clicked.connect(self.set_ramp_rate)
        self.nplc_set_btn.clicked.connect(self.set_nplc_from_ui)

        self.logic.sig_last_set.connect(self.update_set)
        self.logic.sig_new_read.connect(self.update_read)
        self.logic.sig_on_off.connect(self.on_off_label)
        self.logic.sig_nplc.connect(self.update_nplc)
        self.logic.sig_error.connect(self.report_error)
        forward_panel_jobs(self)
        self._sig_scan_active.connect(self._show_scan_active)

    def stop_scan(self):
        """A scan starts to use the instrument (called off the GUI thread).
        Everything on the panel works on, except Close."""
        self._scan_active = True
        self._sig_scan_active.emit(True)
        return True

    def start_scan(self):
        """The scan ended."""
        self._scan_active = False
        self._sig_scan_active.emit(False)
        return True

    def _show_scan_active(self, active):
        self.disconnect_btn.setEnabled(not active)
        self.disconnect_btn.setToolTip("A running scan uses this instrument." if active else "")

    def force_stop(self):
        self.logic.request_force_stop()

    def reset(self):
        self.logic.do_reset = True
        self.logic.start()

    def set_ramp_rate(self):
        val = float(self.ramp_rate.value())
        self._use_ramp_rate(val)
        if self._saved is not None:
            self._saved.set("ramp_rate", val, DEFAULT_RAMP_RATE_V_PER_S)
        self.panel_changed.emit(change_text("set_ramp_rate", f"{val:g} V/s"))

    def set_nplc_from_ui(self):
        self.request_measurement_nplc(float(self.nplc_spinBox.value()))

    def request_measurement_nplc(self, value):
        if not self.is_connected:
            print("device not connected")
            return
        if self.logic.isRunning():
            print("device is busy; NPLC was not changed")
            return
        self.logic.requested_nplc = value
        self.logic.do_set_nplc = True
        self.logic.start()

    def update_nplc(self, readback):
        voltage_nplc, current_nplc = readback
        if np.isclose(voltage_nplc, current_nplc, rtol=0.0, atol=1e-9):
            nplc = voltage_nplc
            milliseconds_60_hz = nplc / 60.0 * 1000.0
            milliseconds_50_hz = nplc / 50.0 * 1000.0
            text = (
                f"Current: {nplc:g} NPLC "
                f"(~{milliseconds_60_hz:g} ms @60 Hz / "
                f"{milliseconds_50_hz:g} ms @50 Hz)"
            )
        else:
            text = (
                f"Current: voltage {voltage_nplc:g} NPLC, "
                f"current {current_nplc:g} NPLC"
            )
        self.nplc_current_label.setText(text)

    def report_error(self, message):
        print(f"Keithley24xx error: {message}")

    def update_sour_func(self, t):
        if t == "volt":
            self.logic.sour_func_to_volt()
        if t == "curr":
            self.logic.sour_func_to_curr()
        self.panel_changed.emit(change_text("set_source_function", t))

    def update_sens_func(self, t):
        if t == "volt":
            self.logic.sens_func_to_volt()
        if t == "curr":
            self.logic.sens_func_to_curr()

    def update_set(self, val):
        # Use scientific notation so very small or very large numbers are rendered accurately
        if self.logic.sour == "volt":
            t = f"last set: {val:.4e} volts"
        elif self.logic.sour == "curr":
            t = f"last set: {val:.4e} Amps"
        self.sour_label.setText(t)

    def update_read(self, val):
        # Use scientific notation for accurate representation of small readings
        if self.logic.sens == "volt":
            t = f"last read: {val:.4e} volts"
        elif self.logic.sens == "curr":
            t = f"last read: {val:.4e} Amps"
        self.sens_label.setText(t)

    def when_go_button_clicked(self):
        if not self.is_connected:
            print("device not connected")
            return
        val = float(self.next_pos_le.text())
        self.logic.update_next_pos(val)
        if self.logic.sour == "volt":
            self.logic.do_volt = True
        if self.logic.sour == "curr":
            self.logic.do_curr = True
        self.logic.start()

    def when_read_clicked(self):
        if not self.is_connected:
            print("device not connected")
            return
        self.logic.do_read = True
        self.logic.start()

    def when_connect_clicked(self):
        if self.is_connected:
            print("device already connected")
            return
        self.logic.addr = self.address_cb.currentText()
        self.logic.do_connect = True
        self.logic.start()

    def when_close_clicked(self):
        if not self.is_connected:
            print("device not connected")
            return
        if self._scan_active:
            print("a running scan uses this instrument")
            return
        self.logic.do_close = True
        self.logic.start()

    def on_off_label(self, state):
        if state:
            t = "ON"
            self.is_connected = True
        else:
            t = "OFF"
            self.is_connected = False
            self.nplc_current_label.setText("Current: -- NPLC")
        self.label_on_off.setText(t)

    def set_curr(self, val):
        self.logic.update_next_pos(val)
        self.logic.do_curr = True
        self.logic.start()

    def set_volt(self, val):
        self.logic.update_next_pos(val)
        self.logic.do_volt = True
        self.logic.start()
        while self.logic.isRunning():
            time.sleep(0.1)

    def terminate_dev(self):
        try:
            if self.is_connected:
                # Stop any ongoing operations
                self.logic.force_stop = True
                
                # Wait for any running thread to finish
                if self.logic.isRunning():
                    self.logic.wait(2000)  # Wait up to 2 seconds
                
                # Safely disconnect the device
                self.logic.close()
                
                # Update connection status
                self.is_connected = False
                self.on_off_label(False)
                
                print("Keithley24xx terminated safely.")
            else:
                print("Device was not connected.")
        except Exception as e:
            print(f"Error during termination: {e}")
        finally:
            # Ensure cleanup even if errors occur
            self.is_connected = False
            if hasattr(self.logic, 'k24xxHardware'):
                self.logic.k24xxHardware.inst = None

if __name__ == "__main__":
    app = QtWidgets.QApplication(sys.argv)
    window = Keithley24xx()
    window.show()
    app.exec()
