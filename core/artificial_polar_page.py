"""The page of a polar artificial channel: lines through a center."""

from __future__ import annotations

from PyQt6 import QtWidgets

from zcore.channels.polar import ROLES

from .artificial_map import polar_lines
from .artificial_page import ArtificialPage, NumberBox, label

ROLE_HELP = {
    "along": "Position on the line through the center.",
    "across": "Distance of the line from the center.",
    "angle": "Direction of the line in degrees: 0 points to +x, and it grows counter-clockwise.",
    "center_x": "The x of the center, in the units of the x output.",
    "center_y": "The y of the center, in the units of the y output.",
}


class ArtificialPolarPage(ArtificialPage):
    LINES = staticmethod(polar_lines)
    EQUAL_AXES = True
    _angle_in_use = None

    def _build_coordinates(self, grid: QtWidgets.QGridLayout) -> None:
        self.name_edits = {role: QtWidgets.QLineEdit() for role in ROLES}
        self.angle_box = NumberBox(ROLE_HELP["angle"])
        self.angle_box.valueChanged.connect(self._on_edited)
        grid.addWidget(label("Names of the scan channels"), 0, 0, 1, 3)
        for index, role in enumerate(ROLES):
            row, place = divmod(index, 3)
            edit = self.name_edits[role]
            edit.setToolTip(f"The name of the scan channel for {role}. {ROLE_HELP[role]}")
            edit.textEdited.connect(self._on_edited)
            grid.addWidget(label(role, "head", ROLE_HELP[role]), 2 * row + 1, place)
            grid.addWidget(edit, 2 * row + 2, place)
        angle = QtWidgets.QHBoxLayout()
        angle.addWidget(label("Angle of the line", tip=ROLE_HELP["angle"]))
        angle.addWidget(self.angle_box, 1)
        angle.addWidget(label("degrees", "head"))
        grid.addLayout(angle, 5, 0, 1, 3)

    def _config(self) -> dict:
        return {
            **self._outputs_config(),
            "center": dict(zip("xy", self._center())),
            "angle": self.angle_box.value(),
            "channels": {role: edit.text().strip() or role for role, edit in self.name_edits.items()},
        }

    def _show_coordinates(self, config: dict) -> None:
        center, names = config.get("center") or {}, config.get("channels") or {}
        self._show_center([float(center.get(axis) or 0.0) for axis in "xy"])
        self.angle_box.show_number(config.get("angle") or 0.0)
        for role, edit in self.name_edits.items():
            edit.setText(str(names.get(role) or role))

    def _update_ranges(self) -> None:
        # Set moves all three, so it starts from the angle in use. Another
        # center keeps an angle that was typed.
        if self.logic.angle != self._angle_in_use:
            self._angle_in_use = self.logic.angle
            self.new_boxes[2].setValue(self.logic.angle)
        self.range_labels[2].setText("degrees")
        for shown, box, role in zip(self.name_labels, self.new_boxes, ROLES):
            shown.setToolTip(ROLE_HELP[role])
            box.setToolTip(ROLE_HELP[role])

    def _new_values_at(self, outputs) -> dict[str, float]:
        """On the line of the new angle, which can differ from the present one."""
        turned = self.logic.draft({**self.logic.to_config(), "angle": self.new_boxes[2].value()})
        return turned.values_at(outputs)

    def _update_state_labels(self, state: dict) -> None:
        super()._update_state_labels(state)
        if not self._edited and abs(self.angle_box.value() - self.logic.angle) > 1e-8:
            self._load_from_logic_config()  # a move turned the line
