"""The page of a linear artificial channel (n and E over two outputs)."""

from __future__ import annotations

from PyQt6 import QtWidgets

from .artificial_map import linear_lines
from .artificial_page import ArtificialPage, NumberBox, label


class ArtificialLinearPage(ArtificialPage):
    LINES = staticmethod(linear_lines)
    _points_center = (0.0, 0.0)  # the center that belongs to the three points shown

    def _build_coordinates(self, grid: QtWidgets.QGridLayout) -> None:
        self.name_edits = [QtWidgets.QLineEdit() for _axis in "xy"]
        for edit in self.name_edits:
            edit.setToolTip("The name of the scan channel.")
            edit.textEdited.connect(self._on_edited)
        # Per point: ((output x, y), (artificial x, y)).
        self.pair_boxes = [[[NumberBox() for _axis in "xy"] for _side in range(2)] for _pair in range(3)]
        tip = "Three points where you know the outputs and the values that belong to them."
        heads = [label(axis, "head", tip) for axis in "xy"]
        for column, head in enumerate((*heads, *self.name_edits), start=1):
            grid.addWidget(head, 0, column)
            grid.setColumnStretch(column, 1)
        for row, (outputs, values) in enumerate(self.pair_boxes, start=1):
            grid.addWidget(label(f"Point {row}", tip=tip), row, 0)
            for column, box in enumerate((*outputs, *values), start=1):
                box.valueChanged.connect(self._on_edited)
                grid.addWidget(box, row, column)

    def _config(self) -> dict:
        names = [
            edit.text().strip() or name for edit, name in zip(self.name_edits, self.logic.artificial_channels)
        ]
        return {
            **self._outputs_config(),
            "artificial_channels": dict(zip("xy", names)),
            "coordinate_pairs": [
                [[box.value() for box in boxes] for boxes in pair] for pair in self.pair_boxes
            ],
            "center": dict(zip("xy", self._center())),
        }

    def _show_coordinates(self, config: dict) -> None:
        pairs, names = config["coordinate_pairs"], config["artificial_channels"]
        if len(pairs) != 3:
            raise ValueError("coordinate_pairs must contain exactly 3 pairs.")
        for edit, axis in zip(self.name_edits, "xy"):
            edit.setText(str(names[axis]))
        for boxes, pair in zip(self.pair_boxes, pairs):
            for box_xy, value_xy in zip(boxes, pair):
                for box, value in zip(box_xy, value_xy):
                    box.show_number(value)
        # A file saved before phase 2 U8 has no center; it follows from the
        # points in any case (``_on_draft``).
        self._show_center([float((config.get("center") or {}).get(axis) or 0.0) for axis in "xy"])
        self._points_center = self._center()

    def _on_draft(self, draft) -> None:
        """The three points give the center."""
        self._show_center(draft.center)
        self._points_center = self._center()

    def _on_center_edited(self) -> None:
        """Another center moves the three points along."""
        center = self._center()
        self._loading = True
        for outputs, _values in self.pair_boxes:
            for box, new, old in zip(outputs, center, self._points_center):
                box.setValue(box.value() + new - old)
        self._loading = False
        self._points_center = center
        self._on_edited()

    def _update_ranges(self) -> None:
        for shown, name in zip(self.range_labels, self.logic.movers):
            low, high = self.logic.artificial_channel_limits[name]
            shown.setText(f"{low:.6g} to {high:.6g}")
