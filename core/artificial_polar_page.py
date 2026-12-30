"""The page of a polar artificial channel (phase 2 U5): lines through a center
that is set by hand or follows an autoposition device."""

from __future__ import annotations

from PyQt6 import QtCore, QtWidgets

from zcore.channels.polar import ROLES

from .artificial_page import ArtificialPage
from .nested_menu import NestedMenu

BY_HAND = "Set by hand"
ROLE_HELP = {
    "along": "Position on the line through the center.",
    "across": "Distance of the line from the center.",
    "angle": "Direction of the line in degrees: 0 points to +x, and it grows counter-clockwise.",
    "center_x": "The x of the center, in the units of the x output.",
    "center_y": "The y of the center, in the units of the y output.",
}


class ArtificialPolarPage(ArtificialPage):
    def _build_widgets(self) -> None:
        self.ocx_nested_menu, self.ocy_nested_menu = NestedMenu(order=24), NestedMenu(order=25)
        self.ocx_readback_menu, self.ocy_readback_menu = NestedMenu(order=24), NestedMenu(order=25)
        for menu in (self.ocx_readback_menu, self.ocy_readback_menu):
            menu.setToolTip("The channel that tells where this output is now.")
        for menu in (self.ocx_nested_menu, self.ocy_nested_menu, self.ocx_readback_menu, self.ocy_readback_menu):
            menu.label.setText("")
            menu.button.setText("choose")
        self.low_boxes = [_value_box() for _axis in "xy"]
        self.high_boxes = [_value_box() for _axis in "xy"]
        self.scale_edits = [QtWidgets.QLineEdit() for _axis in "xy"]
        for edit in self.scale_edits:
            edit.setPlaceholderText("volts")
            edit.setToolTip("Leave both blank to give lengths in volts.")
        self.center_boxes = [_value_box() for _axis in "xy"]
        self.offset_boxes = [_value_box() for _axis in "xy"]
        self.follow_combo = QtWidgets.QComboBox()
        self.follow_combo.setToolTip(
            "Take the center from the last run of an autoposition device. "
            "It must move the same two output channels."
        )
        self.angle_box = _value_box()
        self.angle_box.setToolTip(ROLE_HELP["angle"])
        self.name_edits = {role: QtWidgets.QLineEdit() for role in ROLES}
        self.setconfig_pushButton = QtWidgets.QPushButton("Set Config")
        self.saveconfig_pushButton = QtWidgets.QPushButton("Save Config")
        self.loadconfig_pushButton = QtWidgets.QPushButton("Load Config")

        config_box = QtWidgets.QGroupBox("Config")
        grid = QtWidgets.QGridLayout(config_box)
        for column, text in ((1, "x"), (2, "y")):
            grid.addWidget(QtWidgets.QLabel(text), 0, column)
        rows = (
            ("Output channel", (self.ocx_nested_menu, self.ocy_nested_menu)),
            ("Readback", (self.ocx_readback_menu, self.ocy_readback_menu)),
            ("Lowest value", self.low_boxes),
            ("Highest value", self.high_boxes),
            ("Micrometers per volt", self.scale_edits),
            ("Center from", None),
            ("Center", self.center_boxes),
            ("Offset added to it", self.offset_boxes),
            ("Angle (degrees)", None),
        )
        for row, (text, widgets) in enumerate(rows, start=1):
            label = QtWidgets.QLabel(text)
            grid.addWidget(label, row, 0)
            if text == "Center from":
                grid.addWidget(self.follow_combo, row, 1, 1, 2)
            elif text.startswith("Angle"):
                grid.addWidget(self.angle_box, row, 1)
            else:
                for column, widget in enumerate(widgets, start=1):
                    grid.addWidget(widget, row, column)
        names = QtWidgets.QGridLayout()
        for column, role in enumerate(ROLES):
            label = QtWidgets.QLabel(role)
            label.setToolTip(ROLE_HELP[role])
            self.name_edits[role].setToolTip(f"The scan channel for {role}. {ROLE_HELP[role]}")
            names.addWidget(label, 0, column)
            names.addWidget(self.name_edits[role], 1, column)
        grid.addWidget(QtWidgets.QLabel("Scan channel names"), len(rows) + 1, 0)
        grid.addLayout(names, len(rows) + 1, 1, 1, 2)
        buttons = QtWidgets.QHBoxLayout()
        for button in (self.setconfig_pushButton, self.saveconfig_pushButton, self.loadconfig_pushButton):
            buttons.addWidget(button)
        buttons.addStretch(1)
        grid.addLayout(buttons, len(rows) + 2, 0, 1, 3)
        grid.setColumnStretch(1, 1)
        grid.setColumnStretch(2, 1)

        self.set_boxes = {role: _value_box() for role in ROLES[:3]}
        self.setvalue_pushButton = QtWidgets.QPushButton("Set")
        self.readvalue_pushButton = QtWidgets.QPushButton("Read")
        self.name_labels = [QtWidgets.QLabel() for _index in range(7)]
        self.target_labels = [QtWidgets.QLabel("Unknown") for _index in range(3)]
        self.state_labels = [QtWidgets.QLabel("Unknown") for _index in range(7)]
        value_box = QtWidgets.QGroupBox("Values")
        values = QtWidgets.QGridLayout(value_box)
        for column, text in enumerate(("Channel", "New value", "Target", "Now")):
            values.addWidget(QtWidgets.QLabel(text), 0, column)
        for row, label in enumerate(self.name_labels):
            values.addWidget(label, row + 1, 0)
            if row < 3:
                values.addWidget(self.set_boxes[ROLES[row]], row + 1, 1)
                values.addWidget(self.target_labels[row], row + 1, 2)
            values.addWidget(self.state_labels[row], row + 1, 3)
        values.addWidget(self.setvalue_pushButton, 8, 1)
        values.addWidget(self.readvalue_pushButton, 8, 3)
        for column in (1, 2, 3):
            values.setColumnStretch(column, 1)

        self.log_plainTextEdit = QtWidgets.QPlainTextEdit()
        self.log_plainTextEdit.setReadOnly(True)
        layout = QtWidgets.QVBoxLayout(self)
        layout.addWidget(config_box)
        layout.addWidget(value_box)
        layout.addWidget(self.log_plainTextEdit, 1)
        self.follow_combo.currentIndexChanged.connect(self._show_center_source)

    # --- config ----------------------------------------------------------------

    def _load_from_logic_config(self) -> None:
        self._show_config(self.logic.to_config())
        self._update_config_labels()

    def _show_config(self, config: dict) -> None:
        self._show_outputs(config)
        limits = config["original_channel_limits"]
        scale = config.get("um_per_volt") or {}
        center = config.get("center") or {}
        follow = config.get("follow") or {}
        offset = follow.get("offset") or {}
        for index, axis in enumerate("xy"):
            self.low_boxes[index].setValue(float(limits[axis][0]))
            self.high_boxes[index].setValue(float(limits[axis][1]))
            value = scale.get(axis)
            self.scale_edits[index].setText("" if value is None else f"{float(value):.12g}")
            self.center_boxes[index].setValue(float(center.get(axis) or 0.0))
            self.offset_boxes[index].setValue(float(offset.get(axis) or 0.0))
        self.angle_box.setValue(float(config.get("angle") or 0.0))
        names = config.get("channels") or {}
        for role, edit in self.name_edits.items():
            edit.setText(str(names.get(role) or role))
        self._offer_center_devices(str(follow.get("device") or ""))

    def _apply_config(self) -> None:
        outputs = self._chosen_output_names()
        self.logic.apply_config(
            {
                "original_channels": dict(zip("xy", outputs)),
                "readbacks": {"x": self.ocx_readback_menu.name, "y": self.ocy_readback_menu.name},
                "original_channel_limits": {
                    axis: [low.value(), high.value()]
                    for axis, low, high in zip("xy", self.low_boxes, self.high_boxes)
                },
                "um_per_volt": {axis: _scale(edit) for axis, edit in zip("xy", self.scale_edits)},
                "center": {axis: box.value() for axis, box in zip("xy", self.center_boxes)},
                "follow": {
                    "device": self.follow_combo.currentData() or "",
                    "offset": {axis: box.value() for axis, box in zip("xy", self.offset_boxes)},
                },
                "angle": self.angle_box.value(),
                "channels": {role: edit.text().strip() or role for role, edit in self.name_edits.items()},
            }
        )

    def refresh_center_devices(self) -> None:
        self._offer_center_devices(self.follow_combo.currentData() or "")

    def _offer_center_devices(self, chosen: str) -> None:
        """Fill the list of center sources and choose ``chosen``. A device
        that is gone stays in the list, and Set Config says so."""
        blocker = QtCore.QSignalBlocker(self.follow_combo)
        self.follow_combo.clear()
        self.follow_combo.addItem(BY_HAND, "")
        devices = self._center_devices()
        for device in devices:
            self.follow_combo.addItem(f"Follow {device}", device)
        if chosen and chosen not in devices:
            self.follow_combo.addItem(f"Follow {chosen} (not there)", chosen)
        self.follow_combo.setCurrentIndex(self.follow_combo.findData(chosen))
        del blocker
        self._show_center_source()

    def _show_center_source(self, *_args) -> None:
        follows = bool(self.follow_combo.currentData())
        for box in self.center_boxes:
            box.setEnabled(not follows)
            box.setToolTip("The autoposition device gives the center." if follows else "")
        for box in self.offset_boxes:
            box.setEnabled(follows)
            box.setToolTip("" if follows else "Only used when the center follows a device.")

    # --- values --------------------------------------------------------------------

    def _chosen_target(self) -> dict[str, float]:
        return {name: self.set_boxes[role].value() for role, name in zip(ROLES, self.logic.movers)}

    def _value_names(self) -> tuple[str, ...]:
        return (*self.logic.artificial_channels, *self.logic.original_channels)

    def _update_config_labels(self) -> None:
        unit = "um" if self.logic.um_per_volt else "V"
        units = (unit, unit, "degrees")
        for index, (label, name) in enumerate(zip(self.name_labels, self._value_names())):
            label.setText(f"{name} ({units[index]})" if index < 3 else name)
        # Set moves all three, so it starts from the angle in use.
        self.set_boxes["angle"].setValue(self.logic.angle)

    def _update_target_labels(self, target: dict) -> None:
        for label, name in zip(self.target_labels, self.logic.movers):
            if name in target:
                value = target[name]
                label.setText("Unknown" if value is None else self._format_value(value))

    def _update_state_labels(self, state: dict) -> None:
        for label, name in zip(self.state_labels, self._value_names()):
            if name in state:
                label.setText(self._format_value(state[name]))


def _value_box() -> QtWidgets.QDoubleSpinBox:
    box = QtWidgets.QDoubleSpinBox()
    box.setDecimals(6)
    box.setRange(-1e9, 1e9)
    return box


def _scale(edit: QtWidgets.QLineEdit) -> float | None:
    text = edit.text().strip()
    if not text:
        return None
    try:
        return float(text)
    except ValueError:
        raise ValueError(f"'{text}' is not a number of micrometers per volt.") from None
