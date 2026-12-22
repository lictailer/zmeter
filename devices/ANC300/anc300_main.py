"""ANC300 panel. All device I/O runs in the logic worker, never in UI slots."""
import math

from PyQt6 import QtCore, QtWidgets

from core.device_log import append_device_log, configure_device_log

from .anc300_hardware import FREQUENCY_RANGE_HZ, MAX_STEP_VOLTAGE, SCANNER_AXES, STEPPER_AXES
from .anc300_logic import RATIO_RANGE, SCANNER_MODES, STEPPER_MODES, Anc300Logic

DEFAULT_PORT = "COM6"
EDITED_STYLE = "background-color: #ffe08a; color: black;"
MODULE_VOLTAGE = 150.0  # So a value above the step limit is still shown as it is.


class SettingField:
    """One device setting on the panel: the value last read and an optional edit."""

    def __init__(self, widget):
        self.widget = widget
        self.available = False
        self._read = None
        signal = widget.currentTextChanged if isinstance(widget, QtWidgets.QComboBox) else widget.valueChanged
        signal.connect(lambda _value: self.mark())

    def value(self):
        if isinstance(self.widget, QtWidgets.QComboBox):
            return self.widget.currentText()
        return self.widget.value()

    @property
    def edited(self):
        return self.available and self.value() != self._read

    def mark(self):
        self.widget.setStyleSheet(EDITED_STYLE if self.edited else "")

    def show_read(self, value, discard_edit):
        """Show what the device reports; keep an unsent edit unless told otherwise."""
        keep = None if discard_edit or not self.edited else self.value()
        self.available = value is not None
        if self.available:
            self._put(value)
            self._read = self.value()  # As the widget rounds it.
            if keep is not None:
                self._put(keep)
        self.mark()

    def _put(self, value):
        if isinstance(self.widget, QtWidgets.QComboBox):
            if self.widget.findText(value) < 0:
                self.widget.addItem(value)  # A mode chosen on the front panel.
            self.widget.setCurrentText(value)
        else:
            self.widget.setValue(type(self.widget.value())(value))


class ANC300(QtWidgets.QWidget):
    route_commands_in_background = True

    def __init__(self, hardware=None):
        super().__init__()
        self.logic = Anc300Logic(hardware)
        self._busy = False
        self.fields = {}  # (axis, setting) -> SettingField
        self.position_labels, self.target_spinboxes = {}, {}
        self.step_spinboxes, self.ratio_spinboxes = {}, {}
        self.setWindowTitle("attocube ANC300")

        outer = QtWidgets.QVBoxLayout(self)
        outer.addLayout(self._build_connection_row())
        outer.addLayout(self._build_action_row())
        self.controls = QtWidgets.QWidget()
        controls = QtWidgets.QVBoxLayout(self.controls)
        controls.setContentsMargins(0, 0, 0, 0)
        controls.addWidget(self._build_steppers())
        controls.addWidget(self._build_scanners())
        controls.addLayout(self._build_settings_row())
        outer.addWidget(self.controls)
        for field in self.controls.findChildren((QtWidgets.QAbstractSpinBox, QtWidgets.QComboBox)):
            field.installEventFilter(self)
        note = QtWidgets.QLabel(
            "Positions are counted steps, not a measurement. Steps made on the controller's front panel "
            "are not counted; press Set zero after them. Set the voltage that feeds the scanner DC input "
            "to 0 before Ground all or Enable all.")
        note.setWordWrap(True)
        outer.addWidget(note)
        self.log = QtWidgets.QPlainTextEdit()
        configure_device_log(self.log)
        outer.addWidget(self.log, 1)

        self.logic.sig_connected.connect(lambda _connected: self._update_controls())
        self.logic.sig_scan_active.connect(lambda _active: self._update_controls())
        self.logic.sig_busy.connect(self._set_busy)
        self.logic.finished.connect(lambda: self._set_busy(False))
        self.logic.sig_position.connect(self._show_position)
        self.logic.sig_settings.connect(self._show_settings)
        self.logic.sig_log.connect(lambda level, message: append_device_log(self.log, level, message))
        self._update_controls()

    # ---- construction -----------------------------------------------
    @staticmethod
    def _button(text, slot, tooltip=""):
        button = QtWidgets.QPushButton(text)
        button.setToolTip(tooltip)
        button.clicked.connect(lambda _checked=False: slot())
        return button

    @staticmethod
    def _spinbox(kind, low, high, decimals=None, suffix=""):
        spinbox = kind()
        if decimals is not None:
            spinbox.setDecimals(decimals)
        spinbox.setRange(low, high)
        spinbox.setSuffix(suffix)
        spinbox.setKeyboardTracking(False)
        return spinbox

    def _build_connection_row(self):
        row = QtWidgets.QHBoxLayout()
        row.addWidget(QtWidgets.QLabel("COM port"))
        self.address_lineEdit = QtWidgets.QLineEdit(DEFAULT_PORT)
        row.addWidget(self.address_lineEdit)
        self.connect_button = self._button("Connect", self.request_connect,
                                           "Reads the settings. Changes no output.")
        self.disconnect_button = self._button("Disconnect", lambda: self.logic.submit(self.logic.disconnect),
                                              "Leaves every mode and output as it is.")
        self.status_label = QtWidgets.QLabel()
        for widget in (self.connect_button, self.disconnect_button, self.status_label):
            row.addWidget(widget)
        return row

    def _build_action_row(self):
        row = QtWidgets.QHBoxLayout()
        self.stop_button = self._button("Stop", self.logic.stop_motion, "Stops stepping within about 0.2 s.")
        self.ground_button = self._button("Ground all", lambda: self.logic.submit(self.logic.ground_all),
                                          "All five axes to gnd, at once.")
        self.enable_button = self._button(
            "Enable all", lambda: self.logic.submit(self.logic.enable_all),
            "Steppers to stp; scanner axes to inp with the DC input on, at once.")
        for button in (self.stop_button, self.ground_button, self.enable_button):
            row.addWidget(button)
        return row

    def _build_steppers(self):
        box = QtWidgets.QGroupBox("Steppers (ANM150)")
        grid = QtWidgets.QGridLayout(box)
        headers = ("Axis", "Mode", "Step voltage", "Frequency", "Down/up ratio", "Position (steps)", "",
                   "Target", "", "Steps", "", "")
        for column, text in enumerate(headers):
            grid.addWidget(QtWidgets.QLabel(text), 0, column)
        for row, (channel, axis) in enumerate(STEPPER_AXES.items(), 1):
            mode = self._mode_combo(axis, STEPPER_MODES)
            voltage = self._spinbox(QtWidgets.QDoubleSpinBox, 0, MODULE_VOLTAGE, 2, " V")
            voltage.setToolTip(f"Update accepts at most {MAX_STEP_VOLTAGE:g} V.")
            self.fields[axis, "voltage"] = SettingField(voltage)
            frequency = self._spinbox(QtWidgets.QSpinBox, *FREQUENCY_RANGE_HZ, suffix=" Hz")
            self.fields[axis, "frequency"] = SettingField(frequency)
            ratio = self._spinbox(QtWidgets.QDoubleSpinBox, *RATIO_RANGE, 3)
            ratio.setSingleStep(0.01)
            ratio.setValue(1)
            ratio.setToolTip("Size of one down step relative to one up step. ZMeter setting, applies at once.")
            ratio.valueChanged.connect(lambda value, name=channel: self.logic.change_ratio(name, value))
            position = QtWidgets.QLabel("0")
            position.setFrameShape(QtWidgets.QFrame.Shape.StyledPanel)
            position.setMinimumWidth(80)
            target = self._spinbox(QtWidgets.QDoubleSpinBox, -1e7, 1e7, 1)
            steps = self._spinbox(QtWidgets.QSpinBox, 1, 100000)
            steps.setValue(10)
            self.ratio_spinboxes[channel], self.position_labels[channel] = ratio, position
            self.target_spinboxes[channel], self.step_spinboxes[channel] = target, steps
            widgets = (
                QtWidgets.QLabel(f"{channel} (axis {axis})"), mode, voltage, frequency, ratio, position,
                self._button("Set zero", lambda name=channel: self.logic.submit(self.logic.zero_position, name)),
                target, self._button("Move", lambda name=channel: self._move(name)),
                steps, self._button("Step up", lambda name=channel: self._step(name, 1)),
                self._button("Step down", lambda name=channel: self._step(name, -1)))
            for column, widget in enumerate(widgets):
                grid.addWidget(widget, row, column)
        return box

    def _build_scanners(self):
        box = QtWidgets.QGroupBox("Scanner (ANM200)")
        grid = QtWidgets.QGridLayout(box)
        for column, text in enumerate(("Axis", "Mode", "DC input")):
            grid.addWidget(QtWidgets.QLabel(text), 0, column)
        grid.setColumnStretch(3, 1)
        for row, axis in enumerate(SCANNER_AXES, 1):
            dc_input = QtWidgets.QComboBox()
            dc_input.addItems(("off", "on"))
            self.fields[axis, "dc_input"] = SettingField(dc_input)
            for column, widget in enumerate(
                    (QtWidgets.QLabel(f"Axis {axis}"), self._mode_combo(axis, SCANNER_MODES), dc_input)):
                grid.addWidget(widget, row, column)
        return box

    def _mode_combo(self, axis, modes):
        combo = QtWidgets.QComboBox()
        combo.addItems(modes)
        self.fields[axis, "mode"] = SettingField(combo)
        return combo

    def _build_settings_row(self):
        row = QtWidgets.QHBoxLayout()
        self.update_button = self._button("Update", self._update, "Sends every highlighted setting to the device.")
        self.sync_button = self._button(
            "Sync from device", lambda: self.logic.submit(self.logic.sync_from_device),
            "Reads every setting from the device. Discards highlighted edits.")
        row.addWidget(self.update_button)
        row.addWidget(self.sync_button)
        return row

    # ---- actions ----------------------------------------------------
    def request_connect(self, address=None):
        """Connect in the worker. ``address`` comes from the workbook, else the panel's port is used."""
        if address is not None:
            if not address.strip():
                append_device_log(self.log, "ERROR", "The workbook row has no COM port; not connecting")
                return False
            self.address_lineEdit.setText(address)
        return self.logic.submit(self.logic.connect, self.address_lineEdit.text().strip())

    def edited_settings(self):
        changes = {}
        for (axis, setting), field in self.fields.items():
            if field.edited:
                value = field.value()
                changes.setdefault(axis, {})[setting] = value == "on" if setting == "dc_input" else value
        return changes

    def _update(self):
        changes = self.edited_settings()
        if changes:
            self.logic.submit(self.logic.update_settings, changes)
        else:
            append_device_log(self.log, "INFO", "No edited settings to send")

    def _move(self, channel):
        self.logic.submit(self.logic.move_to, channel, self.target_spinboxes[channel].value())

    def _step(self, channel, direction):
        self.logic.submit(self.logic.step_by, channel, direction * self.step_spinboxes[channel].value())

    def eventFilter(self, watched, event):
        """Scrolling over a field must not change it."""
        if event.type() == QtCore.QEvent.Type.Wheel:
            event.ignore()
            return True
        return super().eventFilter(watched, event)

    # ---- display ----------------------------------------------------
    def _show_settings(self, settings, discard_edits):
        for axis, values in settings.items():
            for setting, value in values.items():
                if setting == "dc_input" and value is not None:
                    value = "on" if value else "off"
                # Modes and DC inputs changed by Enable all or Ground all always show the real state.
                self.fields[axis, setting].show_read(
                    value, discard_edits or setting in ("mode", "dc_input"))
        self._update_controls()

    def _show_position(self, channel, position):
        self.position_labels[channel].setText("unknown" if math.isnan(position) else f"{position:.10g}")

    def _set_busy(self, busy):
        self._busy = busy
        self._update_controls()

    def _update_controls(self):
        connected, scanning = self.logic.connected, self.logic.scan_active
        idle = not self._busy and not scanning
        self.controls.setEnabled(connected and idle)
        self.ground_button.setEnabled(connected and idle)
        self.enable_button.setEnabled(connected and idle)
        self.address_lineEdit.setEnabled(not connected and idle)
        self.connect_button.setEnabled(not connected and idle)
        self.disconnect_button.setEnabled(connected and idle)
        self.stop_button.setEnabled(connected)  # A queued manual set can move without the panel worker.
        for field in self.fields.values():
            field.widget.setEnabled(field.available)
        self.status_label.setText("Not connected" if not connected else
                                  "In use by a scan" if scanning else
                                  "Working" if self._busy else "Connected")

    # ---- ZMeter lifecycle -------------------------------------------
    def stop_scan(self): self.logic.stop_scan()
    def start_scan(self): self.logic.start_scan()
    def force_stop(self): return self.logic.force_stop()
    def terminate_dev(self): return self.logic.terminate_dev()
