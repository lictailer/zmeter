"""PyQt6 widget for the SP150 monochromator."""

from __future__ import annotations

from functools import partial
from pathlib import Path

from PyQt6 import QtCore, QtWidgets, uic

from core.shared_runtime.visa import VisaRuntime
from zui.panel_changes import forward_panel_jobs
from zui.panel_settings import PanelSetting, PanelSettingsBox

from .sp150_hardware import SP150Hardware
from .sp150_logic import SP150Logic


class SP150(QtWidgets.QWidget):
    # A setting was changed from this panel (see zui.panel_changes).
    panel_changed = QtCore.pyqtSignal(str)

    def __init__(
        self,
        hardware: SP150Hardware | None = None,
        visa_runtime: VisaRuntime | None = None,
        move_timeout_s: float = 120.0,
        poll_interval_s: float = 0.25,
        completion_tolerance_nm: float = 0.1,
        upward_settle_s: float = 1.0,
        downward_settle_s: float = 10.0,
        empty_response_retries: int = 2,
    ) -> None:
        super().__init__()
        uic.loadUi(str(Path(__file__).with_name("sp150.ui")), self)
        self.logic = SP150Logic(
            hardware=hardware or SP150Hardware(visa_runtime=visa_runtime),
            move_timeout_s=move_timeout_s,
            poll_interval_s=poll_interval_s,
            completion_tolerance_nm=completion_tolerance_nm,
            upward_settle_s=upward_settle_s,
            downward_settle_s=downward_settle_s,
            empty_response_retries=empty_response_retries,
        )
        self._connect_signals()
        self.settings_box = PanelSettingsBox(self, (
            PanelSetting(
                "downward_settle_s", "Wait after a move to a shorter wavelength", "s",
                downward_settle_s, 0.0, 100.0, partial(setattr, self.logic, "downward_settle_s"),
                "The time before the wavelength is read back and the scan goes on.",
            ),
            PanelSetting(
                "upward_settle_s", "Wait after a move to a longer wavelength", "s",
                upward_settle_s, 0.0, 100.0, partial(setattr, self.logic, "upward_settle_s"),
                "The time before the wavelength is read back and the scan goes on.",
            ),
        ))
        self.layout().addWidget(self.settings_box)
        self.use_saved_settings = self.settings_box.use
        self.label_3.setText("ready")

    def _connect_signals(self) -> None:
        self.pushButton.clicked.connect(self._set_wavelength_from_ui)
        self.pushButton_3.clicked.connect(
            lambda: self.logic.submit_ui_job(self.logic.get_wavelength)
        )
        self.logic.sig_last_wavelength.connect(self._update_wavelength)
        self.logic.sig_setting_wavelength.connect(self._update_status)
        self.logic.sig_connected.connect(self._update_connection)
        self.logic.sig_status.connect(self._update_status)
        self.logic.sig_error.connect(self._update_error)
        forward_panel_jobs(self)

    def connect(
        self,
        address: str,
        timeout_ms: int = 10_000,
        query_delay_s: float = 1.0,
    ) -> bool:
        return self.logic.connect(
            address,
            timeout_ms=timeout_ms,
            query_delay_s=query_delay_s,
        )

    def disconnect(self) -> None:
        self.logic.disconnect()

    def start_scan(self) -> bool:
        return self.logic.start_scan()

    def stop_scan(self) -> bool:
        return self.logic.stop_scan()

    def force_stop(self) -> bool:
        return self.logic.force_stop()

    def terminate_dev(self) -> bool:
        return self.logic.terminate_dev()

    def _set_wavelength_from_ui(self) -> None:
        try:
            value = float(self.lineEdit.text())
        except ValueError:
            self._update_error("Enter a numeric wavelength")
            return
        self.logic.submit_ui_job(self.logic.set_wavelength, value)

    def _update_wavelength(self, value: object) -> None:
        self.label_3.setText(f"last read: {float(value):.2f} nm")

    def _update_connection(self, connected: bool) -> None:
        status = "connected" if connected else "disconnected"
        self.setWindowTitle(f"SP150 ({status})")

    def _update_status(self, message: str) -> None:
        self.label_3.setText(str(message))

    def _update_error(self, message: str) -> None:
        self.label_3.setText(f"SP150 error: {message}")
