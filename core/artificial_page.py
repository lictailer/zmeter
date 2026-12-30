"""The page of one artificial channel (phase 2 U4 to U8): the settings on the
left; the plot of its coordinates and limits, and Read and Set with Stop, on
the right. ``artificial_linear_page.py`` and ``artificial_polar_page.py`` add
what belongs to one type.

An edited setting shows in the plot at once and is used from **Set Config** on.
The page builds its settings from the boxes (``_config``) as the data that a
config file has (``to_config``), so the plot, Set Config and Load share one way.
"""

from __future__ import annotations

import json
import threading
from collections.abc import Callable
from copy import deepcopy

from PyQt6 import QtCore, QtWidgets

from zcore.channels.output_pair import STEP_PERCENT, STEP_WAIT_MS
from zcore.channels.providers import HISTORY
from zui.device_log import append_device_log, configure_device_log

from .artificial_channel_logic import ArtificialChannelLogic
from .artificial_plot import LEGEND, ArtificialPlot
from .nested_menu import NestedMenu

STYLE = """
QGroupBox { font-weight: bold; border: 1px solid #d5dbe1; border-radius: 6px; margin-top: 9px; padding-top: 8px; }
QGroupBox::title { subcontrol-origin: margin; left: 10px; padding: 0 4px; }
QLabel[role="head"] { color: #666666; }
QLabel[role="now"], QLabel[role="cursor"] { font-weight: bold; }
QPushButton[role="main"] {
    background: #257de0; color: white; border: none; border-radius: 4px; padding: 6px 16px; font-weight: bold;
}
QPushButton[role="main"]:hover { background: #1d6bc4; }
QPushButton[role="main"]:disabled { background: #b9c4cf; }
"""
UNSET = "Changed, not in use yet: press Set Config."


class NumberBox(QtWidgets.QDoubleSpinBox):
    """A number with up to 9 decimals, without the zeros at its end. The
    decimal mark is a point whatever the system uses; a typed comma becomes
    one."""

    def __init__(self, tip: str = "", *, at_once: bool = False):
        super().__init__()
        self.setLocale(QtCore.QLocale.c())
        self.setDecimals(9)
        self.setRange(-1e15, 1e15)
        self.setButtonSymbols(QtWidgets.QAbstractSpinBox.ButtonSymbols.NoButtons)
        self.setKeyboardTracking(at_once)
        self.setMinimumWidth(76)
        self.setToolTip(tip)

    def textFromValue(self, value: float) -> str:
        text = f"{value:.{self.decimals()}f}".rstrip("0").rstrip(".")
        return "0" if text in ("", "-0") else text

    def validate(self, text: str, position: int):
        return super().validate(text.replace(",", "."), position)

    def show_number(self, value) -> None:
        """Show a setting; one that does not fit is not cut silently."""
        value = float(value)
        if not self.minimum() <= value <= self.maximum():
            raise ValueError(f"the number {value:g} is too large for this window.")
        self.setValue(value)

    def wheelEvent(self, event) -> None:
        event.ignore()  # no value changes by scrolling over it


def label(text: str, role: str = "", tip: str = "") -> QtWidgets.QLabel:
    made = QtWidgets.QLabel(text)
    if role:
        made.setProperty("role", role)
    made.setToolTip(tip)
    return made


class ArtificialPage(QtWidgets.QWidget):
    """A type defines ``LINES`` (``artificial_map.py``), ``EQUAL_AXES``,
    ``_build_coordinates``, ``_config`` and ``_show_coordinates``.

    ``change(mutate)`` runs ``mutate()``, which installs a new configuration,
    and undoes it when it is refused (``SessionChannels.change_artificial``).
    ``is_busy()``: the running scan uses this channel or its outputs.
    """

    sig_configured = QtCore.pyqtSignal()  # Set Config was applied
    # The move of Set Value ended; the text says what failed ("" when nothing).
    sig_move_ended = QtCore.pyqtSignal(str)
    LINES: Callable
    EQUAL_AXES = False

    def __init__(
        self,
        logic: ArtificialChannelLogic,
        setter_equipment_info: dict,
        parent: QtWidgets.QWidget | None = None,
        *,
        getter_equipment_info: dict | None = None,
        history_channels=(),
        is_busy: Callable[[], bool] | None = None,
        change: Callable[[Callable[[], None]], object] | None = None,
    ):
        super().__init__(parent)
        self.logic = logic
        self._change = change or self._change_alone
        self._is_busy = is_busy or (lambda: False)
        self._move_thread: threading.Thread | None = None
        self._loading = True  # the boxes are being filled
        self._edited = False  # the boxes differ from the configuration in use
        self._shown = logic  # the channel in the plot: ``logic`` or a draft
        self._drawn = None  # what the plot was drawn for
        channel_choices, available = self._build_channel_choices(setter_equipment_info)
        self._channel_choices = deepcopy(channel_choices)
        self._available_original_channels = available
        self._readback_choices, _ = self._build_channel_choices(getter_equipment_info or {})
        self._history_channels = frozenset(history_channels)

        self._build_widgets()
        configure_device_log(self.log_plainTextEdit)
        self.log_plainTextEdit.setMinimumHeight(70)  # the window fits a small screen
        for menu in (self.ocx_nested_menu, self.ocy_nested_menu):
            menu.set_choices(deepcopy(channel_choices))
        self._refresh_readback_choices()
        self._connect_signals()
        self._load_from_logic_config()
        self._loading = False
        self._update_target_labels(self.logic.state)
        self._update_state_labels(self.logic.state)
        self._append_log(
            "INFO",
            f"Artificial channel ready: {'/'.join(self.logic.artificial_channels)} "
            f"mapped to {'/'.join(self.logic.original_channels)}.",
        )

    # --- what a type defines ------------------------------------------------------

    def _build_coordinates(self, grid: QtWidgets.QGridLayout) -> None:
        """Add the boxes of the coordinates to ``grid``, above the center."""
        raise NotImplementedError

    def _config(self) -> dict:
        """The settings of the boxes as ``to_config`` data."""
        raise NotImplementedError

    def _show_coordinates(self, config: dict) -> None:
        """Show ``to_config`` data in the boxes of ``_build_coordinates``."""
        raise NotImplementedError

    def _on_center_edited(self) -> None:
        self._on_edited()

    def _update_ranges(self) -> None:
        """The configuration in use changed: the ranges of the new values."""

    # --- widgets --------------------------------------------------------------------

    def _build_widgets(self) -> None:
        self.setStyleSheet(STYLE)
        left = QtWidgets.QVBoxLayout()
        left.addWidget(self._build_outputs())
        left.addWidget(self._build_coordinate_box())
        self.setconfig_pushButton = QtWidgets.QPushButton("Set Config")
        self.setconfig_pushButton.setProperty("role", "main")
        self.setconfig_pushButton.setToolTip("Use these settings. No output moves.")
        self.saveconfig_pushButton = QtWidgets.QPushButton("Save Config")
        self.loadconfig_pushButton = QtWidgets.QPushButton("Load Config")
        buttons = QtWidgets.QHBoxLayout()
        buttons.addWidget(self.setconfig_pushButton)
        buttons.addStretch(1)
        buttons.addWidget(self.loadconfig_pushButton)
        buttons.addWidget(self.saveconfig_pushButton)
        left.addLayout(buttons)
        self.message_label = QtWidgets.QLabel()
        self.message_label.setWordWrap(True)
        self.message_label.setMinimumHeight(34)
        self.message_label.setAlignment(QtCore.Qt.AlignmentFlag.AlignTop)
        left.addWidget(self.message_label)
        self.log_plainTextEdit = QtWidgets.QPlainTextEdit()
        self.log_plainTextEdit.setReadOnly(True)
        left.addWidget(self.log_plainTextEdit, 1)

        right = QtWidgets.QVBoxLayout()
        right.addLayout(self._build_cursor_row())
        self.plot = ArtificialPlot(type(self).LINES, equal_axes=self.EQUAL_AXES)
        self.plot.setToolTip(
            "Drag to move the view, turn the wheel to zoom. A click puts the point into New value; "
            "nothing moves before Set."
        )
        right.addWidget(self.plot, 1)
        legend = QtWidgets.QLabel(LEGEND)
        legend.setAlignment(QtCore.Qt.AlignmentFlag.AlignCenter)
        right.addWidget(legend)
        right.addWidget(self._build_values())

        left_side = QtWidgets.QWidget()
        left_side.setLayout(left)
        left_side.setFixedWidth(430)
        layout = QtWidgets.QHBoxLayout(self)
        layout.addWidget(left_side)
        layout.addLayout(right, 1)

    def _build_outputs(self) -> QtWidgets.QGroupBox:
        self.ocx_nested_menu, self.ocy_nested_menu = NestedMenu(order=24), NestedMenu(order=25)
        self.ocx_readback_menu, self.ocy_readback_menu = NestedMenu(order=24), NestedMenu(order=25)
        for menu in (self.ocx_nested_menu, self.ocy_nested_menu, self.ocx_readback_menu, self.ocy_readback_menu):
            menu.label.hide()
            menu.button.setMinimumWidth(100)
            menu.button.setMaximumWidth(16777215)
            menu.button.setSizePolicy(QtWidgets.QSizePolicy.Policy.Ignored, QtWidgets.QSizePolicy.Policy.Fixed)
            menu.button.setText("choose")
        for menu in (self.ocx_readback_menu, self.ocy_readback_menu):
            menu.setToolTip(
                "The channel that tells where this output is now. History is the last value ZMeter set on it."
            )
        self.ramp_boxes = [QtWidgets.QCheckBox() for _axis in "xy"]
        self.step_box = self._ramp_step_box(
            STEP_PERCENT, " % of range",
            "The step of a move whose outputs do not ramp by themselves, in percent of the range.",
        )
        self.wait_box = self._ramp_step_box(
            STEP_WAIT_MS, " ms", "The wait after each of these steps. 0 is as fast as the devices allow.",
        )
        self.low_boxes = [NumberBox() for _axis in "xy"]
        self.high_boxes = [NumberBox() for _axis in "xy"]
        box = QtWidgets.QGroupBox("Outputs")
        grid = QtWidgets.QGridLayout(box)
        rows = (
            ("Channel", (self.ocx_nested_menu, self.ocy_nested_menu)),
            ("Readback", (self.ocx_readback_menu, self.ocy_readback_menu)),
            ("Ramp", self.ramp_boxes),
            ("Lowest", self.low_boxes),
            ("Highest", self.high_boxes),
            ("Step", (self.step_box,)),
            ("Wait", (self.wait_box,)),
        )
        for column, text in ((1, "x"), (2, "y")):
            grid.addWidget(label(text, "head"), 0, column)
        for row, (text, widgets) in enumerate(rows, start=1):
            grid.addWidget(QtWidgets.QLabel(text), row, 0)
            for column, widget in enumerate(widgets, start=1):
                grid.addWidget(widget, row, column)
        grid.setColumnStretch(1, 1)
        grid.setColumnStretch(2, 1)
        return box

    @staticmethod
    def _ramp_step_box(bounds, unit: str, tip: str) -> NumberBox:
        low, default, high = bounds
        box = NumberBox(f"{tip} {low:g} to {high:g}, default {default:g}.")
        box.setRange(low, high)
        box.setSuffix(unit)
        return box

    def _build_coordinate_box(self) -> QtWidgets.QGroupBox:
        box = QtWidgets.QGroupBox("Coordinates")
        layout = QtWidgets.QVBoxLayout(box)
        grid = QtWidgets.QGridLayout()
        layout.addLayout(grid)
        self._build_coordinates(grid)
        tip = (
            "The output values of the point (0, 0). Autoposition can set it after each run: "
            "tick 'Set the center of the artificial channel' in the panel of that device."
        )
        self.center_boxes = [NumberBox(tip) for _axis in "xy"]
        center = QtWidgets.QHBoxLayout()
        center.addWidget(label("Center (0, 0) at", tip=tip))
        for axis, box_ in zip("xy", self.center_boxes):
            center.addWidget(label(axis, "head"))
            center.addWidget(box_, 1)
        layout.addLayout(center)
        self.formula_label = QtWidgets.QLabel()
        self.formula_label.setWordWrap(True)
        self.formula_label.setProperty("role", "head")
        self.formula_label.setTextInteractionFlags(QtCore.Qt.TextInteractionFlag.TextSelectableByMouse)
        layout.addWidget(self.formula_label)
        return box

    def _build_cursor_row(self) -> QtWidgets.QGridLayout:
        """The four values below the mouse, each under its channel name."""
        grid = QtWidgets.QGridLayout()
        grid.setVerticalSpacing(1)
        grid.addWidget(label("Cursor", "head"), 0, 0)
        self.cursor_names = [label("", "head") for _index in range(4)]
        self.cursor_labels = [label("", "cursor") for _index in range(4)]
        for column, (name, value) in enumerate(zip(self.cursor_names, self.cursor_labels), start=1):
            for shown in (name, value):  # a long name must not widen the page
                shown.setSizePolicy(QtWidgets.QSizePolicy.Policy.Ignored, QtWidgets.QSizePolicy.Policy.Fixed)
                shown.setMinimumWidth(80)
            grid.addWidget(name, 0, column)
            grid.addWidget(value, 1, column)
            grid.setColumnStretch(column, 3 if column < 3 else 2)
        self.cursor_note = QtWidgets.QLabel()
        self.cursor_note.setStyleSheet("color: #b00020")
        self.cursor_note.setToolTip("The outputs cannot go there: it is outside the limits.")
        self.cursor_note.setMinimumWidth(52)
        grid.addWidget(self.cursor_note, 1, 0)
        self.fit_button = QtWidgets.QPushButton("Show all")
        self.fit_button.setToolTip("Fit the view to the limits and the center.")
        grid.addWidget(self.fit_button, 0, 5, 2, 1)
        return grid

    def _build_values(self) -> QtWidgets.QGroupBox:
        """One line for each mover, then one for each output."""
        count = len(self.logic.movers)
        self.new_boxes = [NumberBox(at_once=True) for _index in range(count)]
        self.name_labels = [QtWidgets.QLabel() for _index in range(count + 2)]
        self.target_labels = [QtWidgets.QLabel("Unknown") for _index in range(count)]
        self.now_labels = [label("Unknown", "now") for _index in range(count + 2)]
        self.range_labels = [label("", "head") for _index in range(count + 2)]
        self.setvalue_pushButton = QtWidgets.QPushButton("Set")
        self.setvalue_pushButton.setProperty("role", "main")
        self.setvalue_pushButton.setToolTip("Move the outputs to the new values.")
        self.readvalue_pushButton = QtWidgets.QPushButton("Read")
        self.readvalue_pushButton.setToolTip("Read where the two outputs are now.")
        box = QtWidgets.QGroupBox("Values")
        grid = QtWidgets.QGridLayout(box)
        for column, text in enumerate(("Channel", "New value", "Last target", "Now", "Range")):
            grid.addWidget(label(text, "head"), 0, column)
        for row, name in enumerate(self.name_labels, start=1):
            grid.addWidget(name, row, 0)
            if row <= count:
                grid.addWidget(self.new_boxes[row - 1], row, 1)
                grid.addWidget(self.target_labels[row - 1], row, 2)
            grid.addWidget(self.now_labels[row - 1], row, 3)
            grid.addWidget(self.range_labels[row - 1], row, 4)
        grid.addWidget(self.setvalue_pushButton, 1, 5)
        grid.addWidget(self.readvalue_pushButton, 2, 5)
        for column in (1, 2, 3, 4):
            grid.setColumnStretch(column, 1)
        return box

    # --- the settings in the boxes -------------------------------------------------

    def _outputs_config(self) -> dict:
        return {
            "original_channels": dict(zip("xy", self._chosen_output_names())),
            "readbacks": {"x": self.ocx_readback_menu.name, "y": self.ocy_readback_menu.name},
            "ramp": {axis: box.isChecked() for axis, box in zip("xy", self.ramp_boxes)},
            "ramp_steps": {"step_percent": self.step_box.value(), "wait_ms": self.wait_box.value()},
            "original_channel_limits": {
                axis: [low.value(), high.value()]
                for axis, low, high in zip("xy", self.low_boxes, self.high_boxes)
            },
        }

    def _load_from_logic_config(self) -> None:
        """Show the configuration in use."""
        self._show_config(self.logic.to_config())
        self._edited = False
        self.message_label.clear()
        self._update_config_labels()
        self._draw(self.logic)

    def _show_config(self, config: dict) -> None:
        """Show ``to_config`` data in the boxes; ``_apply_config`` installs
        it."""
        loading, self._loading = self._loading, True
        try:
            limits = config["original_channel_limits"]
            self._show_coordinates(config)
            self._show_outputs(config)
            steps = config.get("ramp_steps") or {}
            self.step_box.show_number(steps.get("step_percent", STEP_PERCENT[1]))
            self.wait_box.show_number(steps.get("wait_ms", STEP_WAIT_MS[1]))
            for index, axis in enumerate("xy"):
                self.low_boxes[index].show_number(limits[axis][0])
                self.high_boxes[index].show_number(limits[axis][1])
        finally:
            self._loading = loading

    def _apply_config(self) -> None:
        """Install the boxes in the logic. Raises when it is refused."""
        self.logic.apply_config(self._config())

    def _show_center(self, center) -> None:
        loading, self._loading = self._loading, True
        for box, value in zip(self.center_boxes, center):
            box.show_number(value)
        self._loading = loading

    def _center(self) -> tuple[float, float]:
        return tuple(box.value() for box in self.center_boxes)

    def _on_edited(self, *_args) -> None:
        """A setting changed: show it in the plot, or what is wrong with it."""
        if self._loading:
            return
        self._edited = True
        try:
            draft = self.logic.draft(self._config())
        except ValueError as exc:
            self._show_message(str(exc), "#b00020")
            return
        self._on_draft(draft)
        self._show_message(UNSET, "#8a5a00")
        self._draw(draft)

    def _on_draft(self, draft) -> None:
        """The edited settings work; ``draft`` is a channel with them."""

    def _show_message(self, text: str, color: str) -> None:
        self.message_label.setStyleSheet(f"color: {color}")
        self.message_label.setText(text)

    # --- the plot ---------------------------------------------------------------------

    def _draw(self, channel) -> None:
        """Show the map of ``channel``: ``self.logic`` or a draft of it."""
        self._shown = channel
        config = channel.to_config()
        formula = config.get("equations") or config["formula"]
        self.formula_label.setText("\n".join(formula.values()).replace("+-", "-"))
        area = (channel.original_channels, dict(channel.original_channel_limits))
        self.plot.show_channel(channel, fit=area != self._drawn)
        self._drawn = area
        for name, text in zip(self.cursor_names, (*channel.original_channels, *channel.movers[:2])):
            name.setText(text)
            name.setToolTip(text)
        self._show_new_value()

    def _show_new_value(self, *_args) -> None:
        self.plot.show_point("new", self.logic.outputs_at(self._chosen_target()))

    def _on_cursor(self, outputs) -> None:
        """The values of the two outputs and of the two lengths below the
        mouse."""
        if outputs is None:
            texts = [""] * 4
        else:
            values = self._shown.values_at(outputs)
            lengths = (values[name] for name in self._shown.movers[:2])
            texts = [f"{value:.6g}" for value in (*outputs, *lengths)]
        for shown, text in zip(self.cursor_labels, texts):
            shown.setText(text)
        self.cursor_note.setText("outside" if outputs and not self._shown.allows(outputs) else "")

    def _on_plot_clicked(self, x: float, y: float) -> None:
        """Put the point into the new values; Set moves there."""
        if self.logic.allows((x, y)):
            values = self._new_values_at((x, y))
            for box, name in zip(self.new_boxes, self.logic.movers):
                box.setValue(values[name])

    def _new_values_at(self, outputs) -> dict[str, float]:
        return self.logic.values_at(outputs)

    def _on_center_changed(self, center) -> None:
        """A scan or an autoposition run set the center."""
        self.plot.show_point("target", None)
        self._update_ranges()
        if self._edited:  # keep the other edits
            self._show_center(center)
            self._on_center_edited()
            return
        self._loading = True
        self._show_coordinates(self.logic.to_config())
        self._loading = False
        self._draw(self.logic)

    # --- signals --------------------------------------------------------------------

    def _connect_signals(self) -> None:
        self.setconfig_pushButton.clicked.connect(self._on_set_config_clicked)
        self.setvalue_pushButton.clicked.connect(self._on_set_value_clicked)
        self.sig_move_ended.connect(self._on_move_ended)
        self.readvalue_pushButton.clicked.connect(self._on_read_clicked)
        for output, readback in self._output_menus():
            output.menu_chosen.connect(
                lambda _name, o=output, r=readback: self._on_output_changed(o, r)
            )
            readback.menu_chosen.connect(self._on_edited)
        for box in self.ramp_boxes:
            box.toggled.connect(self._on_edited)
        for box in (*self.low_boxes, *self.high_boxes, self.step_box, self.wait_box):
            box.valueChanged.connect(self._on_edited)
        for box in self.center_boxes:
            box.valueChanged.connect(lambda _value: self._loading or self._on_center_edited())
        for box in self.new_boxes:
            box.valueChanged.connect(self._show_new_value)
        self.plot.sig_cursor.connect(self._on_cursor)
        self.plot.sig_clicked.connect(self._on_plot_clicked)
        self.fit_button.clicked.connect(self.plot.fit)
        self.saveconfig_pushButton.clicked.connect(self._on_save_config_clicked)
        self.loadconfig_pushButton.clicked.connect(self._on_load_config_clicked)
        self.logic.sig_target_changed.connect(self._update_target_labels)
        self.logic.sig_state_changed.connect(self._update_state_labels)
        self.logic.sig_center_changed.connect(self._on_center_changed)
        self.logic.sig_log.connect(self._append_log)

    def _append_log(self, level, message):
        append_device_log(self.log_plainTextEdit, level, message)

    def _log_event(self, level, message):
        print(message)
        self._append_log(level, message)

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
        self._show_ramp(output, True)
        self._on_edited()

    def _show_ramp(self, output: NestedMenu, ticked: bool) -> None:
        """The Ramp tick of one output. A device with a ramp of its own always
        uses it: the tick cannot be taken away."""
        box = self.ramp_boxes[output is self.ocy_nested_menu]
        own = self.logic.declares_ramp(output.name)
        loading, self._loading = self._loading, True
        box.setChecked(ticked)
        self._loading = loading
        box.setEnabled(not (own and ticked))  # a file without it is refused
        box.setText("by the device" if own else "small steps")
        box.setToolTip(
            "The device ramps this output at the rate set in its own panel. When only this output "
            "has a ramp, it moves first and then the other one."
            if own
            else "Ticked: go to the target in small steps (Step and Wait below). "
            "Not ticked: write the target at once."
        )

    def refresh_readback_choices(self, getter_equipment_info: dict, history_channels) -> None:
        """The readout channels changed. A chosen readback that is gone is
        shown as unresolved; an output that had none gets its default."""
        self._readback_choices, _ = self._build_channel_choices(getter_equipment_info)
        self._history_channels = frozenset(history_channels)
        self._refresh_readback_choices()
        for output, readback in self._output_menus():
            if not (readback.name or readback.unresolved_name):
                self._show_readback(readback, self.logic.default_readback(output.name))
            self._show_ramp(output, self.ramp_boxes[output is self.ocy_nested_menu].isChecked())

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

    def chosen_outputs(self) -> tuple[str, str]:
        menus = (self.ocx_nested_menu, self.ocy_nested_menu)
        return tuple(menu.name or menu.unresolved_name for menu in menus)

    def choose_outputs(self, outputs: tuple[str, str]) -> None:
        self.ocx_nested_menu.set_chosen_one(outputs[0])
        self.ocy_nested_menu.set_chosen_one(outputs[1])
        self._refresh_readback_choices()

    def _show_outputs(self, config: dict) -> None:
        """Choose the outputs and readbacks of ``config``. Files saved before
        the readback choice have none: the default ones."""
        self.choose_outputs(tuple(str(config["original_channels"][axis]) for axis in "xy"))
        readbacks, ramp = config.get("readbacks") or {}, config.get("ramp") or {}
        for axis, (output, readback) in zip("xy", self._output_menus()):
            self._show_ramp(output, bool(ramp.get(axis, True)))
            chosen = str(readbacks.get(axis) or "")
            self._show_readback(readback, chosen or self.logic.default_readback(output.name))

    def _chosen_output_names(self) -> tuple[str, str]:
        """The outputs of the config box; an unresolved one stays as it is."""
        return tuple(
            menu.name.strip() or name
            for menu, name in zip((self.ocx_nested_menu, self.ocy_nested_menu), self.logic.original_channels)
        )

    # --- Set Config --------------------------------------------------------------

    def _change_alone(self, mutate: Callable[[], None]) -> None:
        """``change`` of a page without a session."""
        previous = self.logic.capture_configuration_state()
        try:
            mutate()
        except Exception:
            self.logic.restore_configuration_state(previous, emit_signals=False)
            raise

    def _on_set_config_clicked(self) -> bool:
        try:
            self._change(self._apply_config)
        except Exception as exc:
            self._load_from_logic_config()
            self._log_event("ERROR", f"[ArtificialChannel] Set config failed: {exc}")
            QtWidgets.QMessageBox.warning(self, "Set Config Failed", str(exc))
            return False

        self._load_from_logic_config()
        self.logic.emit_configuration_state(
            target_values=dict.fromkeys(self.logic.movers, "Unknown")
        )
        self._log_event(
            "INFO",
            f"[ArtificialChannel] Configuration applied: {'/'.join(self.logic.artificial_channels)} "
            f"mapped to {'/'.join(self.logic.original_channels)}.",
        )
        # Nothing was written; show where the two outputs are now.
        self._show_present_values()
        self.sig_configured.emit()
        return True

    def _show_present_values(self) -> bool:
        try:
            state = self.logic.read_all_channel_values(adopt=not self._is_busy())
        except Exception as exc:
            self._log_event("WARNING", f"[ArtificialChannel] {exc}")
            return False
        unknown = [
            name for name in self.logic.original_channels if isinstance(state[name], str)
        ]
        if unknown:
            self._log_event(
                "WARNING",
                f"[ArtificialChannel] The present value of {' and '.join(unknown)} is unknown. "
                "Choose a readback channel, then press Set in config.",
            )
        return not unknown

    def _on_read_clicked(self):
        if self._show_present_values():
            state = self.logic.state
            self._log_event(
                "INFO",
                "[ArtificialChannel] Read "
                + ", ".join(
                    f"{name}={self._format_value(state[name])}"
                    for name in (*self.logic.original_channels, *self.logic.artificial_channels)
                    if name in state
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
                "WARNING", "[ArtificialChannel] Not set: a scan or queue write is moving these channels."
            )
            return
        target = self._chosen_target()
        self._log_event(
            "INFO",
            "[ArtificialChannel] Requested artificial target "
            + ", ".join(f"{name}={value:.6f}" for name, value in target.items())
            + ".",
        )
        self._set_value_text = self.setvalue_pushButton.text()
        self.setvalue_pushButton.setText("Stop")
        self.readvalue_pushButton.setEnabled(False)
        self._move_thread = threading.Thread(
            target=self._move, args=(target,), name="artificial-set-value", daemon=True
        )
        self._move_thread.start()

    def _move(self, target: dict[str, float]) -> None:
        failure = ""
        try:
            self.logic.move(target)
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
        self.readvalue_pushButton.setEnabled(True)
        if failure:
            self._log_event("ERROR", f"[ArtificialChannel] Set value failed: {failure}")
            QtWidgets.QMessageBox.warning(self, "Set Value Failed", failure)

    def _on_save_config_clicked(self):
        file_path, _ = QtWidgets.QFileDialog.getSaveFileName(
            self,
            "Save Artificial Channel Config",
            "",
            "JSON Files (*.json);;All Files (*)",
        )
        if file_path == "":
            return
        if not file_path.lower().endswith(".json"):
            file_path = f"{file_path}.json"

        try:
            config = self.logic.to_config()
            with open(file_path, "w", encoding="utf-8") as handle:
                json.dump(config, handle, indent=2)
        except Exception as exc:
            self._log_event("ERROR", f"[ArtificialChannel] Save config failed: {exc}")
            return

        self._log_event("INFO", f"[ArtificialChannel] Config saved to '{file_path}'.")

    def _on_load_config_clicked(self):
        file_path, _ = QtWidgets.QFileDialog.getOpenFileName(
            self,
            "Load Artificial Channel Config",
            "",
            "JSON Files (*.json);;All Files (*)",
        )
        if file_path == "":
            return

        try:
            with open(file_path, "r", encoding="utf-8") as handle:
                config = json.load(handle)

            # Files saved before phase 2 U4 have no type: they are linear.
            kind = config.get("type", "linear")
            if kind != self.logic.type:
                raise ValueError(f"this is a {kind} artificial channel, not a {self.logic.type} one.")
            outputs = [str(config["original_channels"][axis]) for axis in "xy"]
            missing = [name for name in outputs if name not in self._available_original_channels]
            if missing:
                raise ValueError(f"original channel(s) not available: {missing}")
            self._show_config(config)
        except Exception as exc:
            self._log_event("ERROR", f"[ArtificialChannel] Load config failed: {exc}")
            self._load_from_logic_config()
            return

        if not self._on_set_config_clicked():
            self._log_event(
                "ERROR",
                "[ArtificialChannel] Load config failed: imported values could not be applied.",
            )
            return
        self._log_event("INFO", f"[ArtificialChannel] Config loaded from '{file_path}'.")

    # --- values --------------------------------------------------------------------

    def _chosen_target(self) -> dict[str, float]:
        """The target of Set, ``{mover: value}``."""
        return {name: box.value() for name, box in zip(self.logic.movers, self.new_boxes)}

    def _update_config_labels(self) -> None:
        """Another configuration is in use: names and ranges."""
        names = (*self.logic.movers, *self.logic.original_channels)
        for shown, name in zip(self.name_labels, names):
            shown.setText(name)
        for shown, name in zip(self.range_labels[-2:], self.logic.original_channels):
            shown.setText("{:.6g} to {:.6g}".format(*self.logic.original_channel_limits[name]))
        self._update_ranges()

    def _update_state_labels(self, state: dict) -> None:
        for shown, name in zip(self.now_labels, (*self.logic.movers, *self.logic.original_channels)):
            if name in state:
                shown.setText(self._format_value(state[name]))
        outputs = [state.get(name) for name in self.logic.original_channels]
        known = not any(value is None or isinstance(value, str) for value in outputs)
        self.plot.show_point("now", outputs if known else None)

    def _update_target_labels(self, target: dict) -> None:
        values = {name: target.get(name) for name in self.logic.movers}
        for shown, value in zip(self.target_labels, values.values()):
            shown.setText(self._format_value(value))
        known = not any(value is None or isinstance(value, str) for value in values.values())
        self.plot.show_point("target", self.logic.outputs_at(values) if known else None)

    @staticmethod
    def _format_value(value):
        if isinstance(value, str):
            return value
        try:
            return f"{float(value):.6f}"
        except Exception:
            return "Unknown"
