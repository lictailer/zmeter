"""The main window's Scan Range window for a Device Manager start (PR 7).

A list of the devices, each with a "Scan settings…" button that opens the
same popup as in the Device Manager. What the running scan uses is read-only
there.

The window only edits values. ``apply(name, scan_ranges, scan_channels)`` (the
main window) stores them on the Session and saves the working file; it returns
an error text, or "" on success.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping

from PyQt6 import QtWidgets

from zcore.device_config import ScanChannels, ScanRange
from zcore.scan_settings import DeviceChannels
from zcore.session import Session, SessionError
from zui.device_log import append_device_log, configure_device_log

from .scan_settings_popup import ScanSettingsDialog

DEVICE_COLUMN, DRIVER_COLUMN, RANGES_COLUMN, ACTIONS_COLUMN = range(4)
COLUMNS = ("Device", "Driver", "Scan ranges", "")


def _ranges_text(scan_ranges: Mapping[str, ScanRange]) -> str:
    if not scan_ranges:
        return "default"
    parts = []
    for name, scan_range in scan_ranges.items():
        low = "default" if scan_range.low is None else f"{scan_range.low:g}"
        high = "default" if scan_range.high is None else f"{scan_range.high:g}"
        parts.append(f"{name} [{low}, {high}]")
    return ", ".join(parts)


class ScanRangeListWindow(QtWidgets.QWidget):
    """See the module docstring."""

    def __init__(
        self,
        session: Session,
        *,
        channel_info: Callable[[str], DeviceChannels],
        apply: Callable[[str, dict, ScanChannels | None], str],
        config_path: str = "",
        parent=None,
    ):
        super().__init__(parent)
        self.session = session
        self._channel_info = channel_info
        self._apply = apply
        self.setWindowTitle("Scan Range")
        self.resize(820, 460)
        layout = QtWidgets.QVBoxLayout(self)
        self.path_label = QtWidgets.QLabel(f"Scan settings are saved to {config_path}" if config_path else "", self)
        self.path_label.setWordWrap(True)
        layout.addWidget(self.path_label)
        self.status_label = QtWidgets.QLabel("Ready", self)
        layout.addWidget(self.status_label)
        self.table = QtWidgets.QTableWidget(0, len(COLUMNS), self)
        self.table.setHorizontalHeaderLabels(COLUMNS)
        self.table.verticalHeader().setVisible(False)
        self.table.setSelectionMode(QtWidgets.QAbstractItemView.SelectionMode.NoSelection)
        self.table.setEditTriggers(QtWidgets.QAbstractItemView.EditTrigger.NoEditTriggers)
        layout.addWidget(self.table, 3)
        self.log_plainTextEdit = QtWidgets.QPlainTextEdit(self)
        configure_device_log(self.log_plainTextEdit, visible_lines=6)
        layout.addWidget(self.log_plainTextEdit, 1)
        self.refresh()

    # --- the main window calls these ------------------------------------------

    def set_status(self, status) -> None:
        self.status_label.setText(str(status))

    def append_log(self, level, message) -> None:
        append_device_log(self.log_plainTextEdit, level, message)

    def run_dialog(self, dialog: QtWidgets.QDialog) -> bool:
        """Tests replace this."""
        return dialog.exec() == QtWidgets.QDialog.DialogCode.Accepted

    # --- list -------------------------------------------------------------------

    def refresh(self) -> None:
        devices = self.session.devices()
        self.table.setRowCount(0)
        for row, device in enumerate(devices):
            self.table.insertRow(row)
            self.table.setItem(row, DEVICE_COLUMN, QtWidgets.QTableWidgetItem(device.name))
            self.table.setItem(row, DRIVER_COLUMN, QtWidgets.QTableWidgetItem(device.driver or "?"))
            ranges_item = QtWidgets.QTableWidgetItem(_ranges_text(device.entry.scan_ranges))
            ranges_item.setToolTip("An empty bound uses the driver's maximum range")
            self.table.setItem(row, RANGES_COLUMN, ranges_item)
            button = QtWidgets.QPushButton("Scan settings…", self.table)
            button.setEnabled(not device.entry.problem)
            button.clicked.connect(lambda _=False, name=device.name: self.open_scan_settings(name))
            self.table.setCellWidget(row, ACTIONS_COLUMN, button)
        self.table.resizeColumnsToContents()
        self.table.horizontalHeader().setSectionResizeMode(RANGES_COLUMN, QtWidgets.QHeaderView.ResizeMode.Stretch)

    def showEvent(self, event):  # noqa: N802 - Qt name
        self.refresh()
        super().showEvent(event)

    def scan_settings_dialog(self, name: str) -> ScanSettingsDialog:
        device = self.session.device(name)
        try:
            channels = self._channel_info(name)
        except Exception as exc:  # noqa: BLE001 - shown in the popup
            channels = DeviceChannels(problem=f"could not read the channels: {type(exc).__name__}: {exc}")
        return ScanSettingsDialog(
            name,
            channels,
            scan_ranges=device.entry.scan_ranges,
            scan_channels=device.entry.scan_channels,
            closed=self.session.closed(),
            in_use=self.session.in_use(name),
            parent=self,
        )

    def open_scan_settings(self, name: str) -> bool:
        """Open the popup and apply its values on OK. True when they were
        stored."""
        try:
            dialog = self.scan_settings_dialog(name)
        except SessionError:
            return False
        if not self.run_dialog(dialog) or not dialog.editable:
            return False
        return self.apply_scan_settings(name, dialog.scan_ranges(), dialog.scan_channels())

    def apply_scan_settings(self, name: str, scan_ranges: dict, scan_channels: ScanChannels | None) -> bool:
        entry = self.session.device(name).entry
        if dict(entry.scan_ranges) == dict(scan_ranges) and entry.scan_channels == scan_channels:
            return False
        error = self._apply(name, dict(scan_ranges), scan_channels)
        self.refresh()
        if error:
            self.set_status(f"{name}: scan settings not changed")
            self.append_log("ERROR", f"{name}: scan settings not changed: {error}")
            return False
        return True
