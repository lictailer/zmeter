from __future__ import annotations

import json
import threading
from copy import deepcopy
from typing import Callable

from PyQt6 import QtCore, QtWidgets, uic

from zcore.channels.providers import HISTORY
from zui.device_log import append_device_log, configure_device_log

from .artificial_channel_logic import ArtificialChannelLogic
from .nested_menu import NestedMenu


class ArtificialChannel2D(QtWidgets.QWidget):
    # The move of Set Value ended; the text says what failed ("" when nothing).
    sig_move_ended = QtCore.pyqtSignal(str)

    def __init__(
        self,
        logic: ArtificialChannelLogic,
        setter_equipment_info: dict,
        on_config_preflight: Callable[..., None] | None = None,
        on_config_applied: Callable[[], None] | None = None,
        parent: QtWidgets.QWidget | None = None,
        *,
        getter_equipment_info: dict | None = None,
        history_channels=(),
        is_busy: Callable[[], bool] | None = None,
    ):
        super().__init__(parent)
        uic.loadUi("core/ui/artificial_channel_2D.ui", self)
        self.setWindowFlag(QtCore.Qt.WindowType.Window, True)
        self.setWindowModality(QtCore.Qt.WindowModality.NonModal)

        self.logic = logic
        configure_device_log(self.log_plainTextEdit)
        self._on_config_preflight = on_config_preflight
        self._on_config_applied = on_config_applied
        self._is_busy = is_busy or (lambda: False)
        self._available_original_channels: set[str] = set()
        self._move_thread: threading.Thread | None = None

        self._install_nested_menus(
            setter_equipment_info, getter_equipment_info or {}, history_channels
        )
        self._connect_signals()
        self._load_from_logic_config()
        self._update_target_labels(self.logic.state)
        self._update_state_labels(self.logic.state)
        self.setWindowTitle("artificial channel 2D")
        self._append_log(
            "INFO",
            "Artificial channel ready: "
            f"{self.logic.artificial_channel_x_name}/{self.logic.artificial_channel_y_name} "
            f"mapped to {self.logic.original_channel_x_name}/"
            f"{self.logic.original_channel_y_name}.",
        )

    def _append_log(self, level, message):
        append_device_log(self.log_plainTextEdit, level, message)

    def _log_event(self, level, message):
        print(message)
        self._append_log(level, message)

    def _install_nested_menus(self, setter_equipment_info: dict, getter_equipment_info, history_channels):
        channel_choices, available_channels = self._build_channel_choices(
            setter_equipment_info
        )
        self._channel_choices = deepcopy(channel_choices)
        self._available_original_channels = available_channels

        self.ocx_nested_menu = NestedMenu(order=24)
        self.ocx_nested_menu.label.setText("x: ")
        self.ocx_nested_menu.set_choices(channel_choices)

        self.ocy_nested_menu = NestedMenu(order=25)
        self.ocy_nested_menu.label.setText("y: ")
        self.ocy_nested_menu.set_choices(channel_choices)

        self.gridLayout.replaceWidget(self.OCx_nest, self.ocx_nested_menu)
        self.gridLayout.replaceWidget(self.OCy_nest, self.ocy_nested_menu)
        self.OCx_nest.deleteLater()
        self.OCy_nest.deleteLater()

        self._readback_choices, _ = self._build_channel_choices(getter_equipment_info)
        self._history_channels = frozenset(history_channels)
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
        self._refresh_readback_choices()

    @staticmethod
    def _build_channel_choices(setter_equipment_info: dict):
        channel_choices = []
        available_channels = set()
        for equipment_name, channel_names in setter_equipment_info.items():
            if equipment_name in ("artificial_channel", "default"):
                continue
            channel_names = list(channel_names)
            channel_choices.append({equipment_name: channel_names})
            for channel_name in channel_names:
                available_channels.add(
                    f"{equipment_name}_{channel_name}"
                )
        if not channel_choices:
            channel_choices = [{"none": ["none"]}]
        return channel_choices, available_channels

    def _output_menus(self):
        return (
            (self.ocx_nested_menu, self.ocx_readback_menu),
            (self.ocy_nested_menu, self.ocy_readback_menu),
        )

    def _refresh_readback_choices(self) -> None:
        """The readback menu of each output: the readout channels, and
        History first when ZMeter keeps the last value set on the output."""
        for output, readback in self._output_menus():
            history = [HISTORY] if output.name in self._history_channels else []
            readback.set_choices([*history, *deepcopy(self._readback_choices)])

    def _show_readback(self, menu: NestedMenu, readback: str) -> None:
        if readback:
            menu.set_chosen_one(readback)
        else:
            menu.name = menu.unresolved_name = ""
            menu.button.setText("choose")

    def _on_output_changed(self, output: NestedMenu, readback: NestedMenu) -> None:
        """Another output: offer its own readbacks and take its default."""
        self._refresh_readback_choices()
        self._show_readback(readback, self.logic.default_readback(output.name))

    def refresh_readback_choices(self, getter_equipment_info: dict, history_channels) -> None:
        """The readout channels changed. A chosen readback that is gone is
        shown as unresolved; an output that had none gets its default."""
        self._readback_choices, _ = self._build_channel_choices(getter_equipment_info)
        self._history_channels = frozenset(history_channels)
        self._refresh_readback_choices()
        for output, readback in self._output_menus():
            if not (readback.name or readback.unresolved_name):
                self._show_readback(readback, self.logic.default_readback(output.name))

    def refresh_channel_choices(self, setter_equipment_info: dict) -> None:
        """Refresh both existing menus without replacing their widgets.

        ``NestedMenu.set_choices`` owns selection reconciliation: a still-valid
        choice is retained and a removed choice is made visibly unresolved.
        This wrapper rolls both menus back if either refresh raises so callers
        can keep a catalog application transactional.
        """

        channel_choices, available_channels = self._build_channel_choices(
            setter_equipment_info
        )
        old_choices = deepcopy(self._channel_choices)
        old_available = set(self._available_original_channels)
        old_x = self.ocx_nested_menu.name
        old_y = self.ocy_nested_menu.name

        try:
            self.ocx_nested_menu.set_choices(channel_choices)
            self.ocy_nested_menu.set_choices(channel_choices)
        except Exception:
            self.ocx_nested_menu.set_choices(old_choices)
            self.ocy_nested_menu.set_choices(old_choices)
            self.ocx_nested_menu.set_chosen_one(old_x)
            self.ocy_nested_menu.set_chosen_one(old_y)
            self._available_original_channels = old_available
            raise

        self._channel_choices = deepcopy(channel_choices)
        self._available_original_channels = available_channels

    def _connect_signals(self):
        self.setconfig_pushButton.clicked.connect(self._on_set_config_clicked)
        self.setvalue_pushButton.clicked.connect(self._on_set_value_clicked)
        self.sig_move_ended.connect(self._on_move_ended)
        self.readvalue_pushButton.clicked.connect(self._on_read_clicked)
        for output, readback in self._output_menus():
            output.menu_chosen.connect(
                lambda _name, o=output, r=readback: self._on_output_changed(o, r)
            )
        if hasattr(self, "saveconfig_pushButton"):
            self.saveconfig_pushButton.clicked.connect(self._on_save_config_clicked)
        if hasattr(self, "loadconfig_pushButton"):
            self.loadconfig_pushButton.clicked.connect(self._on_load_config_clicked)
        self.logic.sig_target_changed.connect(self._update_target_labels)
        self.logic.sig_state_changed.connect(self._update_state_labels)
        self.logic.sig_log.connect(self._append_log)

    def _load_from_logic_config(self):
        self.ocx_nested_menu.set_chosen_one(self.logic.original_channel_x_name)
        self.ocy_nested_menu.set_chosen_one(self.logic.original_channel_y_name)
        self._refresh_readback_choices()
        for name, (_output, readback) in zip(self.logic.original_channels, self._output_menus()):
            self._show_readback(readback, self.logic.readback_of(name))

        self.artificialchannelnamex_textEdit.setPlainText(
            self.logic.artificial_channel_x_name
        )
        self.artificialchannelnamey_textEdit.setPlainText(
            self.logic.artificial_channel_y_name
        )

        coordinate_pairs = self.logic.default_coordinate_pairs
        if hasattr(self.logic, "coordinate_pairs"):
            coordinate_pairs = self.logic.coordinate_pairs

        pair_spinboxes = [
            (
                self.pair1_OCx_doubleSpinBox,
                self.pair1_OCy_doubleSpinBox,
                self.pair1_ACx_doubleSpinBox,
                self.pair1_ACy_doubleSpinBox,
            ),
            (
                self.pair2_OCx_doubleSpinBox,
                self.pair2_OCy_doubleSpinBox,
                self.pair2_ACx_doubleSpinBox,
                self.pair2_ACy_doubleSpinBox,
            ),
            (
                self.pair3_OCx_doubleSpinBox,
                self.pair3_OCy_doubleSpinBox,
                self.pair3_ACx_doubleSpinBox,
                self.pair3_ACy_doubleSpinBox,
            ),
        ]

        for pair_widget, pair_value in zip(pair_spinboxes, coordinate_pairs):
            (ocx_box, ocy_box, acx_box, acy_box) = pair_widget
            (oc_xy, ac_xy) = pair_value
            ocx_box.setValue(float(oc_xy[0]))
            ocy_box.setValue(float(oc_xy[1]))
            acx_box.setValue(float(ac_xy[0]))
            acy_box.setValue(float(ac_xy[1]))

        x_low, x_high = self.logic.original_channel_limits[
            self.logic.original_channel_x_name
        ]
        y_low, y_high = self.logic.original_channel_limits[
            self.logic.original_channel_y_name
        ]
        self.OCx_lowlimit_doubleSpinBox.setValue(x_low)
        self.OCx_highlimit_doubleSpinBox.setValue(x_high)
        self.OCy_lowlimit_doubleSpinBox.setValue(y_low)
        self.OCy_highlimit_doubleSpinBox.setValue(y_high)

        self._update_config_labels()

    def _on_set_config_clicked(self) -> bool:
        original_channel_x_name = self.ocx_nested_menu.name.strip()
        original_channel_y_name = self.ocy_nested_menu.name.strip()
        if original_channel_x_name == "":
            original_channel_x_name = self.logic.original_channel_x_name
        if original_channel_y_name == "":
            original_channel_y_name = self.logic.original_channel_y_name

        artificial_channel_x_name = self.artificialchannelnamex_textEdit.toPlainText().strip()
        artificial_channel_y_name = self.artificialchannelnamey_textEdit.toPlainText().strip()
        if artificial_channel_x_name == "":
            artificial_channel_x_name = self.logic.artificial_channel_x_name
        if artificial_channel_y_name == "":
            artificial_channel_y_name = self.logic.artificial_channel_y_name

        coordinate_pairs = (
            (
                (
                    self.pair1_OCx_doubleSpinBox.value(),
                    self.pair1_OCy_doubleSpinBox.value(),
                ),
                (
                    self.pair1_ACx_doubleSpinBox.value(),
                    self.pair1_ACy_doubleSpinBox.value(),
                ),
            ),
            (
                (
                    self.pair2_OCx_doubleSpinBox.value(),
                    self.pair2_OCy_doubleSpinBox.value(),
                ),
                (
                    self.pair2_ACx_doubleSpinBox.value(),
                    self.pair2_ACy_doubleSpinBox.value(),
                ),
            ),
            (
                (
                    self.pair3_OCx_doubleSpinBox.value(),
                    self.pair3_OCy_doubleSpinBox.value(),
                ),
                (
                    self.pair3_ACx_doubleSpinBox.value(),
                    self.pair3_ACy_doubleSpinBox.value(),
                ),
            ),
        )

        x_limits = (
            self.OCx_lowlimit_doubleSpinBox.value(),
            self.OCx_highlimit_doubleSpinBox.value(),
        )
        y_limits = (
            self.OCy_lowlimit_doubleSpinBox.value(),
            self.OCy_highlimit_doubleSpinBox.value(),
        )

        previous_logic_state = self.logic.capture_configuration_state()
        try:
            if self._on_config_preflight is not None:
                self._on_config_preflight(
                    original_channel_x_name=original_channel_x_name,
                    original_channel_y_name=original_channel_y_name,
                    artificial_channel_x_name=artificial_channel_x_name,
                    artificial_channel_y_name=artificial_channel_y_name,
                )
            self.logic.apply_configuration(
                original_channel_x_name=original_channel_x_name,
                original_channel_y_name=original_channel_y_name,
                artificial_channel_x_name=artificial_channel_x_name,
                artificial_channel_y_name=artificial_channel_y_name,
                coordinate_pairs=coordinate_pairs,
                original_channel_x_limits=x_limits,
                original_channel_y_limits=y_limits,
                original_channel_x_readback=self.ocx_readback_menu.name,
                original_channel_y_readback=self.ocy_readback_menu.name,
                emit_signals=False,
            )
            if self._on_config_applied is not None:
                self._on_config_applied()
        except Exception as exc:
            self.logic.restore_configuration_state(
                previous_logic_state,
                emit_signals=False,
            )
            self._load_from_logic_config()
            self._log_event("ERROR", f"[ArtificialChannel2D] Set config failed: {exc}")
            QtWidgets.QMessageBox.warning(self, "Set Config Failed", str(exc))
            return False

        self._update_config_labels()
        self.logic.emit_configuration_state(
            target_values={
                self.logic.artificial_channel_x_name: "Unknown",
                self.logic.artificial_channel_y_name: "Unknown",
            }
        )
        self._log_event(
            "INFO",
            "[ArtificialChannel2D] Configuration applied: "
            f"{self.logic.artificial_channel_x_name}/{self.logic.artificial_channel_y_name} "
            f"mapped to {self.logic.original_channel_x_name}/"
            f"{self.logic.original_channel_y_name}.",
        )
        # Nothing was written; show where the two outputs are now.
        self._show_present_values()
        return True

    def _show_present_values(self) -> bool:
        try:
            state = self.logic.read_all_channel_values(adopt=not self._is_busy())
        except Exception as exc:
            self._log_event("WARNING", f"[ArtificialChannel2D] {exc}")
            return False
        unknown = [
            name for name in self.logic.original_channels if isinstance(state[name], str)
        ]
        if unknown:
            self._log_event(
                "WARNING",
                f"[ArtificialChannel2D] The present value of {' and '.join(unknown)} is unknown. "
                "Choose a readback channel, then press Set in config.",
            )
        return not unknown

    def _on_read_clicked(self):
        if self._show_present_values():
            state = self.logic.state
            self._log_event(
                "INFO",
                "[ArtificialChannel2D] Read "
                + ", ".join(
                    f"{name}={self._format_value(state[name])}"
                    for name in (*self.logic.original_channels, *self.logic.artificial_channels)
                )
                + ".",
            )

    def _on_set_value_clicked(self):
        """Move to the target. A ramp takes as long as the devices need, so
        it runs on its own thread, and the button is Stop meanwhile."""
        if self._move_thread is not None:
            self.logic.stop()
            return
        if self.logic.moving:
            self._log_event(
                "WARNING", "[ArtificialChannel2D] Not set: a scan or queue write is moving these channels."
            )
            return
        target_x = self.ACx_setvalue_doubleSpinBox.value()
        target_y = self.ACy_setvalue_doubleSpinBox.value()
        self._log_event(
            "INFO",
            "[ArtificialChannel2D] Requested artificial target "
            f"{self.logic.artificial_channel_x_name}={target_x:.6f}, "
            f"{self.logic.artificial_channel_y_name}={target_y:.6f}.",
        )
        self._set_value_text = self.setvalue_pushButton.text()
        self.setvalue_pushButton.setText("Stop")
        self._move_thread = threading.Thread(
            target=self._move, args=(target_x, target_y), name="artificial-set-value", daemon=True
        )
        self._move_thread.start()

    def _move(self, target_x: float, target_y: float) -> None:
        failure = ""
        try:
            self.logic.set_artificial_channel_values(target_x, target_y)
        except Exception as exc:
            failure = str(exc) or type(exc).__name__
        try:
            self.sig_move_ended.emit(failure)
        except RuntimeError:  # the window is gone (application shutdown)
            pass

    def _on_move_ended(self, failure: str) -> None:
        self._move_thread.join()
        self._move_thread = None
        self.setvalue_pushButton.setText(self._set_value_text)
        if failure:
            self._log_event("ERROR", f"[ArtificialChannel2D] Set value failed: {failure}")
            QtWidgets.QMessageBox.warning(self, "Set Value Failed", failure)

    def _get_current_config_for_save(self) -> dict:
        coordinate_pairs = []
        for original_xy, artificial_xy in self.logic.coordinate_pairs:
            coordinate_pairs.append(
                [
                    [float(original_xy[0]), float(original_xy[1])],
                    [float(artificial_xy[0]), float(artificial_xy[1])],
                ]
            )

        original_x_limits = self.logic.original_channel_limits[
            self.logic.original_channel_x_name
        ]
        original_y_limits = self.logic.original_channel_limits[
            self.logic.original_channel_y_name
        ]
        artificial_x_limits = self.logic.artificial_channel_limits[
            self.logic.artificial_channel_x_name
        ]
        artificial_y_limits = self.logic.artificial_channel_limits[
            self.logic.artificial_channel_y_name
        ]

        return {
            "original_channels": {
                "x": self.logic.original_channel_x_name,
                "y": self.logic.original_channel_y_name,
            },
            "readbacks": {
                axis: self.logic.readback_of(name)
                for axis, name in zip("xy", self.logic.original_channels)
            },
            "artificial_channels": {
                "x": self.logic.artificial_channel_x_name,
                "y": self.logic.artificial_channel_y_name,
            },
            "coordinate_pairs": coordinate_pairs,
            "original_channel_limits": {
                "x": [float(original_x_limits[0]), float(original_x_limits[1])],
                "y": [float(original_y_limits[0]), float(original_y_limits[1])],
            },
            "artificial_channel_limits": {
                "x": [float(artificial_x_limits[0]), float(artificial_x_limits[1])],
                "y": [float(artificial_y_limits[0]), float(artificial_y_limits[1])],
            },
            "equations": {
                "forward_x": self.logic.equations.get(
                    self.logic.artificial_channel_x_name, "Unknown"
                ),
                "forward_y": self.logic.equations.get(
                    self.logic.artificial_channel_y_name, "Unknown"
                ),
                "inverse_x": self.logic.inverse_equations.get(
                    self.logic.original_channel_x_name, "Unknown"
                ),
                "inverse_y": self.logic.inverse_equations.get(
                    self.logic.original_channel_y_name, "Unknown"
                ),
            },
        }

    def _on_save_config_clicked(self):
        file_path, _ = QtWidgets.QFileDialog.getSaveFileName(
            self,
            "Save Artificial Channel 2D Config",
            "",
            "JSON Files (*.json);;All Files (*)",
        )
        if file_path == "":
            return
        if not file_path.lower().endswith(".json"):
            file_path = f"{file_path}.json"

        try:
            config = self._get_current_config_for_save()
            with open(file_path, "w", encoding="utf-8") as handle:
                json.dump(config, handle, indent=2)
        except Exception as exc:
            self._log_event("ERROR", f"[ArtificialChannel2D] Save config failed: {exc}")
            return

        self._log_event("INFO", f"[ArtificialChannel2D] Config saved to '{file_path}'.")

    def _on_load_config_clicked(self):
        file_path, _ = QtWidgets.QFileDialog.getOpenFileName(
            self,
            "Load Artificial Channel 2D Config",
            "",
            "JSON Files (*.json);;All Files (*)",
        )
        if file_path == "":
            return

        try:
            with open(file_path, "r", encoding="utf-8") as handle:
                config = json.load(handle)

            original_channels = config["original_channels"]
            artificial_channels = config["artificial_channels"]
            coordinate_pairs_raw = config["coordinate_pairs"]
            original_limits = config["original_channel_limits"]
            # Files saved before the readback choice have none: the default.
            readbacks = config.get("readbacks") or {}

            original_channel_x_name = str(original_channels["x"])
            original_channel_y_name = str(original_channels["y"])
            artificial_channel_x_name = str(artificial_channels["x"])
            artificial_channel_y_name = str(artificial_channels["y"])

            if (
                original_channel_x_name not in self._available_original_channels
                or original_channel_y_name not in self._available_original_channels
            ):
                missing = [
                    name
                    for name in (original_channel_x_name, original_channel_y_name)
                    if name not in self._available_original_channels
                ]
                self._log_event(
                    "ERROR",
                    "[ArtificialChannel2D] Load config failed: original channel(s) "
                    f"not available: {missing}",
                )
                return

            if len(coordinate_pairs_raw) != 3:
                raise ValueError("coordinate_pairs must contain exactly 3 pairs.")

            coordinate_pairs = []
            for pair in coordinate_pairs_raw:
                original_xy = pair[0]
                artificial_xy = pair[1]
                coordinate_pairs.append(
                    (
                        (float(original_xy[0]), float(original_xy[1])),
                        (float(artificial_xy[0]), float(artificial_xy[1])),
                    )
                )

            x_limits = (
                float(original_limits["x"][0]),
                float(original_limits["x"][1]),
            )
            y_limits = (
                float(original_limits["y"][0]),
                float(original_limits["y"][1]),
            )
        except Exception as exc:
            self._log_event("ERROR", f"[ArtificialChannel2D] Load config failed: {exc}")
            return

        try:
            self.ocx_nested_menu.set_chosen_one(original_channel_x_name)
            self.ocy_nested_menu.set_chosen_one(original_channel_y_name)
            self._refresh_readback_choices()
            for axis, (output, readback) in zip("xy", self._output_menus()):
                chosen = str(readbacks.get(axis) or "")
                self._show_readback(readback, chosen or self.logic.default_readback(output.name))
            self.artificialchannelnamex_textEdit.setPlainText(artificial_channel_x_name)
            self.artificialchannelnamey_textEdit.setPlainText(artificial_channel_y_name)

            pair_spinboxes = [
                (
                    self.pair1_OCx_doubleSpinBox,
                    self.pair1_OCy_doubleSpinBox,
                    self.pair1_ACx_doubleSpinBox,
                    self.pair1_ACy_doubleSpinBox,
                ),
                (
                    self.pair2_OCx_doubleSpinBox,
                    self.pair2_OCy_doubleSpinBox,
                    self.pair2_ACx_doubleSpinBox,
                    self.pair2_ACy_doubleSpinBox,
                ),
                (
                    self.pair3_OCx_doubleSpinBox,
                    self.pair3_OCy_doubleSpinBox,
                    self.pair3_ACx_doubleSpinBox,
                    self.pair3_ACy_doubleSpinBox,
                ),
            ]

            for widget_group, pair_value in zip(pair_spinboxes, coordinate_pairs):
                (ocx_box, ocy_box, acx_box, acy_box) = widget_group
                (oc_xy, ac_xy) = pair_value
                ocx_box.setValue(float(oc_xy[0]))
                ocy_box.setValue(float(oc_xy[1]))
                acx_box.setValue(float(ac_xy[0]))
                acy_box.setValue(float(ac_xy[1]))

            self.OCx_lowlimit_doubleSpinBox.setValue(float(x_limits[0]))
            self.OCx_highlimit_doubleSpinBox.setValue(float(x_limits[1]))
            self.OCy_lowlimit_doubleSpinBox.setValue(float(y_limits[0]))
            self.OCy_highlimit_doubleSpinBox.setValue(float(y_limits[1]))

            if not self._on_set_config_clicked():
                self._log_event(
                    "ERROR",
                    "[ArtificialChannel2D] Load config failed: imported values could not be applied.",
                )
                return
        except Exception as exc:
            self._log_event("ERROR", f"[ArtificialChannel2D] Load config apply failed: {exc}")
            return

        self._log_event("INFO", f"[ArtificialChannel2D] Config loaded from '{file_path}'.")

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

    @staticmethod
    def _format_value(value):
        if isinstance(value, str):
            return value
        try:
            return f"{float(value):.6f}"
        except Exception:
            return "Unknown"
