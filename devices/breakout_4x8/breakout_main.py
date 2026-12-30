"""Panel for the 4x8 breakout box. Box I/O runs on the logic thread, never in Qt slots.

Left: connection, the live relay matrix with staged edits (Apply / Revert),
and the 12 connector nicknames. Right: the saved configurations and their
file. The ``config`` scan channel always uses the last *saved* table.
"""
from pathlib import Path

from PyQt6 import QtCore, QtWidgets

from zui.device_log import append_device_log, configure_device_log
from zui.panel_changes import forward_panel_jobs

from .breakout_configs import (
    COLUMNS, CONNECTORS, DEVICE_CONTACTS, MEASUREMENT_PINS, ROWS, ConfigBook, relay_bit,
)
from .breakout_hardware import LOCKED_MESSAGE, state_mask
from .breakout_logic import BreakoutLogic

CELL_STYLES = {
    "closed": "background:#2e8b57;color:white;border:1px solid #1e5e3a;",
    "open": "background:#ececec;color:#666;border:1px solid #bbb;",
    "unknown": "background:#f3e2a0;color:#6b5a00;border:1px solid #c9b45a;",
    "to_close": "background:#ececec;color:#2e8b57;border:3px solid #2e8b57;",
    "to_open": "background:#2e8b57;color:white;border:3px solid #c0392b;",
}
CELL_TEXT = {"closed": "on", "open": "", "unknown": "?", "to_close": "+on", "to_open": "-off"}


def relay_name(row, column):
    return f"M{row}-D{column}"


def toggle_relay(mask, row, column, one_per_row=False):
    """Toggle relay (row, column) in mask. With one_per_row (protocol 2), closing
    a relay opens the row's other relays, so each pin keeps at most one contact."""
    bit = relay_bit(row, column)
    if not one_per_row or mask & bit:
        return mask ^ bit
    row_bits = 0xFF << (COLUMNS * (row - 1))
    return (mask & ~row_bits) | bit


def known_mask(state):
    """Mask with unknown rows taken as open (the starting point for staging)."""
    return state_mask(tuple(0 if row is None else row for row in state))


class RelayMatrix(QtWidgets.QWidget):
    """4 x 8 grid of relay cells; emits (row, column) when a cell is clicked."""

    sig_clicked = QtCore.pyqtSignal(int, int)

    def __init__(self, parent=None):
        super().__init__(parent)
        grid = QtWidgets.QGridLayout(self)
        grid.setSpacing(3)
        self.row_labels, self.column_labels, self.cells = [], [], {}
        for column in range(1, COLUMNS + 1):
            label = QtWidgets.QLabel(f"D{column}")
            label.setAlignment(QtCore.Qt.AlignmentFlag.AlignCenter)
            label.setWordWrap(True)
            grid.addWidget(label, 0, column)
            self.column_labels.append(label)
        for row in range(1, ROWS + 1):
            label = QtWidgets.QLabel(f"M{row}")
            grid.addWidget(label, row, 0)
            self.row_labels.append(label)
            for column in range(1, COLUMNS + 1):
                cell = QtWidgets.QToolButton()
                cell.setFixedSize(46, 30)
                cell.setToolTip(relay_name(row, column))
                cell.clicked.connect(lambda _=False, r=row, c=column: self.sig_clicked.emit(r, c))
                grid.addWidget(cell, row, column)
                self.cells[row, column] = cell
        self.kinds = {}
        self.show_state((None,) * ROWS)

    def set_labels(self, book):
        for index, label in enumerate(self.row_labels):
            label.setText(book.label(MEASUREMENT_PINS[index]))
        for index, label in enumerate(self.column_labels):
            label.setText(book.label(DEVICE_CONTACTS[index]))

    def _paint(self, row, column, kind):
        cell = self.cells[row, column]
        self.kinds[row, column] = kind
        cell.setStyleSheet(CELL_STYLES[kind])
        cell.setText(CELL_TEXT[kind])

    def show_state(self, state, staged=None):
        for row in range(1, ROWS + 1):
            for column in range(1, COLUMNS + 1):
                bit = 1 << (column - 1)
                current = state[row - 1]
                if staged is None:
                    kind = "unknown" if current is None else ("closed" if current & bit else "open")
                else:
                    wanted = bool(staged & relay_bit(row, column))
                    if current is None:
                        kind = "to_close" if wanted else "to_open"
                    elif bool(current & bit) == wanted:
                        kind = "closed" if wanted else "open"
                    else:
                        kind = "to_close" if wanted else "to_open"
                self._paint(row, column, kind)

    def show_mask(self, mask):
        for row in range(1, ROWS + 1):
            for column in range(1, COLUMNS + 1):
                self._paint(row, column, "closed" if mask & relay_bit(row, column) else "open")


def change_summary(state, staged):
    """Plain-text summary of a staged change: what closes first, what opens after."""
    closing, opening, unknown_rows = [], [], []
    for row in range(1, ROWS + 1):
        current = state[row - 1]
        if current is None:
            unknown_rows.append(f"M{row}")
        for column in range(1, COLUMNS + 1):
            wanted = bool(staged & relay_bit(row, column))
            closed = None if current is None else bool(current & (1 << (column - 1)))
            if wanted and closed is not True:
                closing.append(relay_name(row, column))
            elif not wanted and closed is not False and current is not None:
                opening.append(relay_name(row, column))
    lines = ["Close first: " + (", ".join(closing) or "nothing"),
             "Then open: " + (", ".join(opening) or "nothing")]
    if unknown_rows:
        lines.append("Unknown rows " + ", ".join(unknown_rows) + ": every relay not marked on is reset open")
    return "\n".join(lines)


class Breakout4x8(QtWidgets.QWidget):
    # A setting was changed from this panel (see zui.panel_changes).
    panel_changed = QtCore.pyqtSignal(str)
    route_commands_in_background = True

    def __init__(self, hardware=None, settings=None):
        super().__init__()
        self.logic = BreakoutLogic(hardware)
        self.settings = settings if settings is not None else QtCore.QSettings("zmeter", "breakout_4x8")
        self.working = ConfigBook()
        self.working_path = ""
        self.dirty = False
        self.staged = None
        self._busy = False
        self.setWindowTitle("Breakout box 4x8")
        self.resize(1100, 640)

        outer = QtWidgets.QVBoxLayout(self)
        columns = QtWidgets.QHBoxLayout()
        outer.addLayout(columns, 1)
        left, right = QtWidgets.QVBoxLayout(), QtWidgets.QVBoxLayout()
        columns.addLayout(left, 3)
        columns.addLayout(right, 2)

        # Connection -------------------------------------------------------
        port = QtWidgets.QHBoxLayout()
        port.addWidget(QtWidgets.QLabel("COM port"))
        self.address_lineEdit = QtWidgets.QLineEdit()
        self.address_lineEdit.setPlaceholderText("Port from lab profile")
        port.addWidget(self.address_lineEdit)
        self.connect_button = QtWidgets.QPushButton("Connect")
        self.disconnect_button = QtWidgets.QPushButton("Disconnect")
        self.read_state_button = QtWidgets.QPushButton("Read state")
        self.read_power_button = QtWidgets.QPushButton("Read power")
        for button in (self.connect_button, self.disconnect_button, self.read_state_button, self.read_power_button):
            port.addWidget(button)
        left.addLayout(port)
        self.info_label = QtWidgets.QLabel("Disconnected")
        left.addWidget(self.info_label)

        # Live matrix --------------------------------------------------------
        live_box = QtWidgets.QGroupBox("Current connections (click cells to stage changes)")
        live = QtWidgets.QVBoxLayout(live_box)
        self.live_matrix = RelayMatrix()
        live.addWidget(self.live_matrix)
        self.summary_label = QtWidgets.QLabel("No staged changes")
        self.summary_label.setWordWrap(True)
        live.addWidget(self.summary_label)
        actions = QtWidgets.QHBoxLayout()
        self.apply_button = QtWidgets.QPushButton("Apply")
        self.revert_button = QtWidgets.QPushButton("Revert")
        self.save_current_button = QtWidgets.QPushButton("Save as new config")
        self.float_button = QtWidgets.QPushButton("Float all...")
        for button in (self.apply_button, self.revert_button, self.save_current_button, self.float_button):
            actions.addWidget(button)
        live.addLayout(actions)
        left.addWidget(live_box)

        # Nicknames ----------------------------------------------------------
        names_box = QtWidgets.QGroupBox("Connector nicknames (saved in the config file)")
        names = QtWidgets.QGridLayout(names_box)
        self.nickname_edits = {}
        for index, connector in enumerate(CONNECTORS):
            row, column = (0, index) if index < ROWS else (1 + (index - ROWS) // 4, (index - ROWS) % 4)
            edit = QtWidgets.QLineEdit()
            edit.setPlaceholderText(connector)
            edit.setMaxLength(32)
            edit.editingFinished.connect(lambda c=connector: self._nickname_edited(c))
            names.addWidget(QtWidgets.QLabel(connector), row, 2 * column)
            names.addWidget(edit, row, 2 * column + 1)
            self.nickname_edits[connector] = edit
        left.addWidget(names_box)

        # Configurations -----------------------------------------------------
        config_box = QtWidgets.QGroupBox("Saved configurations (scan channel: config)")
        configs = QtWidgets.QVBoxLayout(config_box)
        self.config_list = QtWidgets.QListWidget()
        configs.addWidget(self.config_list, 1)
        edit_row = QtWidgets.QHBoxLayout()
        self.new_button = QtWidgets.QPushButton("New")
        self.duplicate_button = QtWidgets.QPushButton("Duplicate")
        self.rename_button = QtWidgets.QPushButton("Rename")
        self.delete_button = QtWidgets.QPushButton("Delete")
        for button in (self.new_button, self.duplicate_button, self.rename_button, self.delete_button):
            edit_row.addWidget(button)
        configs.addLayout(edit_row)
        self.editor_matrix = RelayMatrix()
        configs.addWidget(self.editor_matrix)
        self.switch_button = QtWidgets.QPushButton("Switch to this config")
        configs.addWidget(self.switch_button)
        file_row = QtWidgets.QHBoxLayout()
        self.load_button = QtWidgets.QPushButton("Load...")
        self.save_button = QtWidgets.QPushButton("Save")
        self.save_as_button = QtWidgets.QPushButton("Save as...")
        for button in (self.load_button, self.save_button, self.save_as_button):
            file_row.addWidget(button)
        configs.addLayout(file_row)
        self.file_label = QtWidgets.QLabel("No config file")
        self.file_label.setWordWrap(True)
        configs.addWidget(self.file_label)
        right.addWidget(config_box)

        note = QtWidgets.QLabel(
            "Changes close every new relay before opening any old one; for about 12 ms a pin touches both. "
            "Nothing switches on connect, disconnect, stop, scan end or exit. Readback is firmware state, "
            "not measured continuity.")
        note.setWordWrap(True)
        outer.addWidget(note)
        # Stays visible while the box is locked, whatever the status line says.
        self.lock_label = QtWidgets.QLabel(LOCKED_MESSAGE)
        self.lock_label.setWordWrap(True)
        self.lock_label.setStyleSheet("color: #b00020; font-weight: bold;")
        outer.addWidget(self.lock_label)
        self.status_label = QtWidgets.QLabel("")
        self.status_label.setWordWrap(True)
        outer.addWidget(self.status_label)
        self.log_textEdit = QtWidgets.QPlainTextEdit()
        configure_device_log(self.log_textEdit, visible_lines=5)
        outer.addWidget(self.log_textEdit)

        # Wiring -------------------------------------------------------------
        self.connect_button.clicked.connect(lambda: self.request_connect())
        self.disconnect_button.clicked.connect(lambda: self.logic.submit(self.logic.disconnect))
        self.read_state_button.clicked.connect(lambda: self.logic.submit(self.logic.read_state))
        self.read_power_button.clicked.connect(lambda: self.logic.submit(self.logic.read_power))
        self.live_matrix.sig_clicked.connect(self._live_clicked)
        self.apply_button.clicked.connect(self.apply_staged)
        self.revert_button.clicked.connect(self.revert_staged)
        self.save_current_button.clicked.connect(self.save_current_as_config)
        self.float_button.clicked.connect(self.float_all)
        self.config_list.currentRowChanged.connect(lambda _row: self._show_selected())
        self.editor_matrix.sig_clicked.connect(self._editor_clicked)
        self.new_button.clicked.connect(self.new_config)
        self.duplicate_button.clicked.connect(self.duplicate_config)
        self.rename_button.clicked.connect(self.rename_config)
        self.delete_button.clicked.connect(self.delete_config)
        self.switch_button.clicked.connect(self.switch_to_selected)
        self.load_button.clicked.connect(self.load_file_dialog)
        self.save_button.clicked.connect(self.save_file)
        self.save_as_button.clicked.connect(self.save_file_as)
        self.logic.sig_state.connect(self._state_changed)
        self.logic.sig_power.connect(self._power_changed)
        self.logic.sig_connected.connect(lambda _value: self._update_controls())
        self.logic.sig_busy.connect(self._set_busy)
        self.logic.sig_scan_active.connect(lambda _value: self._update_controls())
        self.logic.finished.connect(lambda: self._set_busy(False))
        self.logic.sig_status.connect(self.status_label.setText)
        self.logic.sig_error.connect(self._error)
        self.logic.sig_log.connect(self.log)
        forward_panel_jobs(self)

        self._load_last_file()
        self._refresh_book()
        self._update_controls()

    # Helpers that tests replace -------------------------------------------
    def ask_name(self, title, default=""):
        text, ok = QtWidgets.QInputDialog.getText(self, title, "Configuration name", text=default)
        return text if ok else None

    def confirm(self, title, text):
        answer = QtWidgets.QMessageBox.question(self, title, text)
        return answer == QtWidgets.QMessageBox.StandardButton.Yes

    def ask_open_path(self):
        path, _ = QtWidgets.QFileDialog.getOpenFileName(self, "Load breakout configurations", self.working_path,
                                                        "JSON (*.json)")
        return path

    def ask_save_path(self):
        path, _ = QtWidgets.QFileDialog.getSaveFileName(self, "Save breakout configurations",
                                                        self.working_path or "breakout_4x8_configs.json",
                                                        "JSON (*.json)")
        return path

    # Logging and status -----------------------------------------------------
    def log(self, level, message):
        append_device_log(self.log_textEdit, level, message)

    def _error(self, message):
        self.status_label.setText("Breakout box error: " + message)
        self.log("error", message)

    def _one_per_row(self):
        return bool(getattr(self.logic.hardware, "one_contact_per_row", False))

    def _power_changed(self, value):
        limit = "; one contact per pin" if self._one_per_row() else ""
        self.info_label.setText(f"{self.logic.hardware.identity or 'Disconnected'}{limit}; coil supply ADC {value} "
                                "(450..575 accepted, about 512 nominal)")

    # Live matrix -------------------------------------------------------------
    def _state_changed(self, state):
        if self.staged is not None and state_mask(state) == self.staged:
            self.staged = None
        self._refresh_live()

    def _refresh_live(self):
        state = self.logic.state
        self.live_matrix.show_state(state, self.staged)
        self.summary_label.setText("No staged changes" if self.staged is None
                                   else change_summary(state, self.staged))
        self._update_controls()

    def _live_clicked(self, row, column):
        base = self.staged if self.staged is not None else known_mask(self.logic.state)
        staged = toggle_relay(base, row, column, self._one_per_row())
        self.staged = None if staged == state_mask(self.logic.state) else staged
        self._refresh_live()

    def apply_staged(self):
        if self.staged is None:
            return False
        return self.logic.submit(self.logic.apply_mask, self.staged)

    def revert_staged(self):
        self.staged = None
        self._refresh_live()

    def float_all(self):
        if not self.confirm("Float all", "Open all 32 relays? Every measurement pin and device contact, "
                                         "including gates, will float."):
            return False
        return self.logic.submit(self.logic.float_all)

    def save_current_as_config(self):
        mask = self.staged if self.staged is not None else state_mask(self.logic.state)
        if mask is None:
            self._error("Some rows are unknown; stage or set them before saving as a config")
            return None
        name = self.ask_name("New configuration from the matrix")
        if not name:
            return None
        return self._add_config(name, mask)

    # Configurations ----------------------------------------------------------
    def selected_number(self):
        item = self.config_list.currentItem()
        return None if item is None else item.data(QtCore.Qt.ItemDataRole.UserRole)

    def _mark_dirty(self):
        self.dirty = True
        self._refresh_file_label()

    def _refresh_file_label(self):
        path = self.working_path or "not saved yet"
        self.file_label.setText(f"File: {path}" + (" (unsaved changes)" if self.dirty else ""))

    def _refresh_book(self, select=None):
        select = self.selected_number() if select is None else select
        self.config_list.blockSignals(True)
        self.config_list.clear()
        for config in self.working.configs:
            item = QtWidgets.QListWidgetItem(f"{config.number}: {config.name}")
            item.setData(QtCore.Qt.ItemDataRole.UserRole, config.number)
            self.config_list.addItem(item)
            if config.number == select:
                self.config_list.setCurrentItem(item)
        if self.config_list.currentItem() is None and self.config_list.count():
            self.config_list.setCurrentRow(0)
        self.config_list.blockSignals(False)
        for connector, edit in self.nickname_edits.items():
            edit.setText(self.working.nickname(connector))
        self.live_matrix.set_labels(self.working)
        self.editor_matrix.set_labels(self.working)
        self._show_selected()
        self._refresh_file_label()

    def _show_selected(self):
        number = self.selected_number()
        self.editor_matrix.show_mask(0 if number is None else self.working.get(number).mask)
        self._update_controls()

    def _add_config(self, name, mask=0):
        try:
            config = self.working.add(name, mask)
        except ValueError as exc:
            self._error(str(exc))
            return None
        self._mark_dirty()
        self._refresh_book(select=config.number)
        return config

    def new_config(self):
        name = self.ask_name("New configuration")
        return self._add_config(name, 0) if name else None

    def duplicate_config(self):
        number = self.selected_number()
        if number is None:
            return None
        config = self.working.duplicate(number)
        self._mark_dirty()
        self._refresh_book(select=config.number)
        return config

    def rename_config(self):
        number = self.selected_number()
        if number is None:
            return None
        name = self.ask_name("Rename configuration", self.working.get(number).name)
        if not name:
            return None
        try:
            config = self.working.rename(number, name)
        except ValueError as exc:
            self._error(str(exc))
            return None
        self._mark_dirty()
        self._refresh_book(select=number)
        return config

    def delete_config(self):
        number = self.selected_number()
        if number is None:
            return False
        config = self.working.get(number)
        if not self.confirm("Delete configuration", f"Delete config {number} ({config.name})? "
                                                    "Its number will not be reused."):
            return False
        self.working.delete(number)
        self._mark_dirty()
        self._refresh_book()
        return True

    def _editor_clicked(self, row, column):
        number = self.selected_number()
        if number is None:
            return
        config = self.working.get(number)
        self.working.set_mask(number, toggle_relay(config.mask, row, column, self._one_per_row()))
        self._mark_dirty()
        self._show_selected()

    def _nickname_edited(self, connector):
        text = self.nickname_edits[connector].text()
        if text.strip() == self.working.nickname(connector):
            return
        try:
            self.working.set_nickname(connector, text)
        except ValueError as exc:
            self._error(str(exc))
            return
        self._mark_dirty()
        self.live_matrix.set_labels(self.working)
        self.editor_matrix.set_labels(self.working)

    def switch_to_selected(self):
        number = self.selected_number()
        if number is None:
            return False
        if self.dirty:
            self._error("Save the config file first; switching uses the saved table, like the config channel")
            return False
        return self.logic.submit(self.logic.switch_config, number)

    # Files ----------------------------------------------------------------------
    def _publish(self, book, path):
        self.logic.publish_book(book, path)
        self.working, self.working_path, self.dirty = book, str(path), False
        self.settings.setValue("config_path", str(path))
        self._refresh_book()

    def load_file(self, path):
        try:
            if self.logic.scan_active:
                raise RuntimeError("Configurations cannot be loaded while a scan runs")
            book = ConfigBook.load(path)
            self._publish(book, path)
            self.log("info", f"Loaded {len(book.configs)} configurations from {path}")
            return True
        except Exception as exc:
            self._error(f"Could not load {path}: {exc}")
            return False

    def load_file_dialog(self):
        if self.dirty and not self.confirm("Load configurations", "Discard unsaved configuration changes?"):
            return False
        path = self.ask_open_path()
        return self.load_file(path) if path else False

    def save_file(self, path=None):
        path = path or self.working_path or self.ask_save_path()
        if not path:
            return False
        try:
            if self.logic.scan_active:
                raise RuntimeError("Configurations cannot be saved while a scan runs")
            book = self.working.copy()
            book.save(path)
            self._publish(book, path)
            self.log("info", f"Saved {len(book.configs)} configurations to {path}")
            return True
        except Exception as exc:
            self._error(f"Could not save {path}: {exc}")
            return False

    def save_file_as(self):
        path = self.ask_save_path()
        return self.save_file(path) if path else False

    def _load_last_file(self):
        path = self.settings.value("config_path", "")
        if path and Path(str(path)).is_file():
            self.load_file(str(path))

    # Controls -------------------------------------------------------------------
    def _set_busy(self, busy):
        self._busy = busy
        self._update_controls()

    def _update_controls(self):
        connected, busy, scanning = self.logic.connected, self._busy, self.logic.scan_active
        # A running scan switches relays itself; its short calls must not make
        # the buttons flicker.
        idle = connected and (scanning or not busy)
        self.address_lineEdit.setEnabled(not busy and not connected)
        self.connect_button.setEnabled(not busy and not connected)
        self.disconnect_button.setEnabled(idle and not scanning)
        self.read_state_button.setEnabled(idle)
        self.read_power_button.setEnabled(idle)
        self.live_matrix.setEnabled(idle)
        self.apply_button.setEnabled(idle and self.staged is not None)
        self.revert_button.setEnabled(self.staged is not None)
        self.float_button.setEnabled(idle)
        self.switch_button.setEnabled(idle and self.selected_number() is not None)
        self.load_button.setEnabled(not scanning)
        self.save_button.setEnabled(not scanning)
        self.save_as_button.setEnabled(not scanning)
        has_selection = self.selected_number() is not None
        for button in (self.duplicate_button, self.rename_button, self.delete_button):
            button.setEnabled(has_selection)
        self.lock_label.setVisible(bool(getattr(self.logic.hardware, "locked", False)))

    # Lifecycle used by the device registry ---------------------------------------
    def request_connect(self, address=None):
        if address is not None:
            self.address_lineEdit.setText(str(address))
        return self.logic.submit(self.logic.connect, self.address_lineEdit.text().strip())

    def stop_scan(self): self.logic.stop_scan()
    def start_scan(self): self.logic.start_scan()
    def force_stop(self): return self.logic.force_stop()
    def terminate_dev(self): return self.logic.terminate_dev()
