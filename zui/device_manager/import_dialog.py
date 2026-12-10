"""The Excel import list (ADR 005, decision 5).

Every workbook row is listed; rows enabled in the workbook are ticked. The
operator picks the rows to keep. Scan-range entries that match no row and
the import's warnings are shown, so nothing is dropped silently. The import
object comes from the start code (core/device_management/excel_import.py);
this dialog only reads its ``devices``, ``unmatched_scan_ranges``,
``warnings`` and ``config(selected)``.
"""

from __future__ import annotations

from PyQt6 import QtCore, QtWidgets


def _bound(value) -> str:
    if value is None:
        return "open"
    try:
        value = float(value)
    except (TypeError, ValueError):
        return str(value)
    if value in (float("inf"), float("-inf")):
        return "open"
    return f"{value:g}"


class ImportDialog(QtWidgets.QDialog):
    COLUMNS = ("Use", "Name", "Driver", "Address", "Scan ranges", "Enabled in workbook")

    def __init__(self, result, source: str = "", parent=None):
        super().__init__(parent)
        self.setWindowTitle("Import device_config.xlsx")
        self.resize(760, 480)
        self._result = result
        layout = QtWidgets.QVBoxLayout(self)
        intro = QtWidgets.QLabel(
            f"Rows of {source or 'the workbook'}. Ticked rows become the device list; rows enabled in "
            "the workbook are ticked. The enabled and connect-on-start columns are not kept. "
            "The workbook and scan_range_limits.json are not changed.",
            self,
        )
        intro.setWordWrap(True)
        layout.addWidget(intro)
        self.table = QtWidgets.QTableWidget(0, len(self.COLUMNS), self)
        self.table.setHorizontalHeaderLabels(self.COLUMNS)
        self.table.verticalHeader().setVisible(False)
        self.table.setEditTriggers(QtWidgets.QAbstractItemView.EditTrigger.NoEditTriggers)
        for row, device in enumerate(result.devices):
            entry = device.entry
            self.table.insertRow(row)
            check = QtWidgets.QTableWidgetItem()
            check.setFlags(QtCore.Qt.ItemFlag.ItemIsUserCheckable | QtCore.Qt.ItemFlag.ItemIsEnabled)
            check.setCheckState(
                QtCore.Qt.CheckState.Checked if device.enabled_in_workbook else QtCore.Qt.CheckState.Unchecked
            )
            check.setData(QtCore.Qt.ItemDataRole.UserRole, entry.name)
            self.table.setItem(row, 0, check)
            ranges = ", ".join(
                f"{channel} [{_bound(rng.low)}, {_bound(rng.high)}]" for channel, rng in entry.scan_ranges.items()
            )
            values = (entry.name, entry.driver, str(entry.address), ranges, "yes" if device.enabled_in_workbook else "no")
            for column, text in enumerate(values, start=1):
                self.table.setItem(row, column, QtWidgets.QTableWidgetItem(text))
        self.table.resizeColumnsToContents()
        layout.addWidget(self.table, 1)

        notes = []
        for item in result.unmatched_scan_ranges:
            notes.append(
                f"Scan range for {item.device_name}.{item.channel} [{_bound(item.low)}, {_bound(item.high)}] "
                "matches no row and is not imported. Set it in the device's scan settings."
            )
        notes.extend(str(warning) for warning in result.warnings)
        self.notes = QtWidgets.QPlainTextEdit("\n".join(notes) or "No warnings.", self)
        self.notes.setReadOnly(True)
        self.notes.setMaximumHeight(110)
        layout.addWidget(self.notes)
        buttons = QtWidgets.QDialogButtonBox(
            QtWidgets.QDialogButtonBox.StandardButton.Ok | QtWidgets.QDialogButtonBox.StandardButton.Cancel,
            parent=self,
        )
        buttons.button(QtWidgets.QDialogButtonBox.StandardButton.Ok).setText("Import ticked rows")
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)

    def selected_names(self) -> set[str]:
        names = set()
        for row in range(self.table.rowCount()):
            item = self.table.item(row, 0)
            if item.checkState() == QtCore.Qt.CheckState.Checked:
                names.add(item.data(QtCore.Qt.ItemDataRole.UserRole))
        return names

    def set_selected(self, names) -> None:
        names = set(names)
        for row in range(self.table.rowCount()):
            item = self.table.item(row, 0)
            ticked = item.data(QtCore.Qt.ItemDataRole.UserRole) in names
            item.setCheckState(QtCore.Qt.CheckState.Checked if ticked else QtCore.Qt.CheckState.Unchecked)

    def config(self):
        return self._result.config(self.selected_names())
