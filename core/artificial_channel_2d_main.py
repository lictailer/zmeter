"""The page of a linear artificial channel (n and E over two outputs)."""

from __future__ import annotations

from PyQt6 import uic

from .artificial_page import ArtificialPage
from .nested_menu import NestedMenu


class ArtificialChannel2D(ArtificialPage):
    def _build_widgets(self) -> None:
        uic.loadUi("core/ui/artificial_channel_2D.ui", self)
        self.ocx_nested_menu = NestedMenu(order=24)
        self.ocx_nested_menu.label.setText("x: ")
        self.ocy_nested_menu = NestedMenu(order=25)
        self.ocy_nested_menu.label.setText("y: ")
        self.gridLayout.replaceWidget(self.OCx_nest, self.ocx_nested_menu)
        self.gridLayout.replaceWidget(self.OCy_nest, self.ocy_nested_menu)
        for placeholder in (self.OCx_nest, self.OCy_nest):
            placeholder.hide()
            placeholder.deleteLater()

        self.ocx_readback_menu = NestedMenu(order=24)
        self.ocy_readback_menu = NestedMenu(order=25)
        for column, menu, text in (
            (2, self.ocx_readback_menu, "x: "),
            (4, self.ocy_readback_menu, "y: "),
        ):
            menu.label.setText(text)
            menu.button.setText("")
            menu.setToolTip(self.readback_label.toolTip())
            self.gridLayout.addWidget(menu, 12, column, 1, 2)

    def _load_from_logic_config(self):
        self._show_config(self.logic.to_config())
        self._update_config_labels()

    def _coordinate_boxes(self):
        """Per coordinate pair: ``((original x, y), (artificial x, y))`` boxes."""
        return tuple(
            tuple(
                tuple(
                    getattr(self, f"pair{number}_{kind}{axis}_doubleSpinBox") for axis in "xy"
                )
                for kind in ("OC", "AC")
            )
            for number in (1, 2, 3)
        )

    def _limit_boxes(self):
        return (
            (self.OCx_lowlimit_doubleSpinBox, self.OCx_highlimit_doubleSpinBox),
            (self.OCy_lowlimit_doubleSpinBox, self.OCy_highlimit_doubleSpinBox),
        )

    def _show_config(self, config: dict) -> None:
        pairs, limits = config["coordinate_pairs"], config["original_channel_limits"]
        names = config["artificial_channels"]
        if len(pairs) != 3:
            raise ValueError("coordinate_pairs must contain exactly 3 pairs.")
        self._show_outputs(config)
        self.artificialchannelnamex_textEdit.setPlainText(str(names["x"]))
        self.artificialchannelnamey_textEdit.setPlainText(str(names["y"]))
        for boxes, pair in zip(self._coordinate_boxes(), pairs):
            for box_xy, value_xy in zip(boxes, pair):
                for box, value in zip(box_xy, value_xy):
                    box.setValue(float(value))
        for boxes, axis in zip(self._limit_boxes(), "xy"):
            for box, value in zip(boxes, limits[axis]):
                box.setValue(float(value))

    def _apply_config(self) -> None:
        output_x, output_y = self._chosen_output_names()
        name_x = self.artificialchannelnamex_textEdit.toPlainText().strip()
        name_y = self.artificialchannelnamey_textEdit.toPlainText().strip()
        limits = [tuple(box.value() for box in boxes) for boxes in self._limit_boxes()]
        self.logic.apply_configuration(
            original_channel_x_name=output_x,
            original_channel_y_name=output_y,
            artificial_channel_x_name=name_x or self.logic.artificial_channel_x_name,
            artificial_channel_y_name=name_y or self.logic.artificial_channel_y_name,
            coordinate_pairs=tuple(
                tuple(tuple(box.value() for box in boxes) for boxes in pair)
                for pair in self._coordinate_boxes()
            ),
            original_channel_x_limits=limits[0],
            original_channel_y_limits=limits[1],
            original_channel_x_readback=self.ocx_readback_menu.name,
            original_channel_y_readback=self.ocy_readback_menu.name,
            emit_signals=False,
        )

    def _chosen_target(self) -> dict[str, float]:
        boxes = (self.ACx_setvalue_doubleSpinBox, self.ACy_setvalue_doubleSpinBox)
        return {name: box.value() for name, box in zip(self.logic.artificial_channels, boxes)}

    def _update_config_labels(self):
        self.ACx_label.setText(self.logic.artificial_channel_x_name)
        self.ACy_label.setText(self.logic.artificial_channel_y_name)
        self.OCx_label.setText(self.logic.original_channel_x_name)
        self.OCy_label.setText(self.logic.original_channel_y_name)

        self.equation1_label.setText(
            self.logic.equations.get(self.logic.artificial_channel_x_name, "Unknown")
        )
        self.equation2_label.setText(
            self.logic.equations.get(self.logic.artificial_channel_y_name, "Unknown")
        )
        self.equation3_label.setText(
            self.logic.inverse_equations.get(self.logic.original_channel_x_name, "Unknown")
        )
        self.equation4_label.setText(
            self.logic.inverse_equations.get(self.logic.original_channel_y_name, "Unknown")
        )

        x_low, x_high = self.logic.artificial_channel_limits[
            self.logic.artificial_channel_x_name
        ]
        y_low, y_high = self.logic.artificial_channel_limits[
            self.logic.artificial_channel_y_name
        ]
        self.ACx_limit_label.setText(f"[{x_low:.6f}, {x_high:.6f}]")
        self.ACy_limit_label.setText(f"[{y_low:.6f}, {y_high:.6f}]")

        self.ACx_setvalue_doubleSpinBox.setRange(x_low, x_high)
        self.ACy_setvalue_doubleSpinBox.setRange(y_low, y_high)

    def _update_state_labels(self, state: dict):
        acx = state.get(self.logic.artificial_channel_x_name, "Unknown")
        acy = state.get(self.logic.artificial_channel_y_name, "Unknown")
        ocx = state.get(self.logic.original_channel_x_name, "Unknown")
        ocy = state.get(self.logic.original_channel_y_name, "Unknown")

        self.ACx_currentvalue_label.setText(self._format_value(acx))
        self.ACy_currentvalue_label.setText(self._format_value(acy))
        self.OCx_value_label.setText(self._format_value(ocx))
        self.OCy_value_label.setText(self._format_value(ocy))
        self.ACx_currentvalue_label.repaint()
        self.ACy_currentvalue_label.repaint()
        self.OCx_value_label.repaint()
        self.OCy_value_label.repaint()

    def _update_target_labels(self, target: dict):
        acx = target.get(self.logic.artificial_channel_x_name, "Unknown")
        acy = target.get(self.logic.artificial_channel_y_name, "Unknown")

        self.ACx_value_label.setText(self._format_value(acx))
        self.ACy_value_label.setText(self._format_value(acy))
        self.ACx_value_label.repaint()
        self.ACy_value_label.repaint()
