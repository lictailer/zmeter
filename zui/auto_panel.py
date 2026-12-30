"""The generic device control panel, built from a ``DeviceSpec`` (ADR 004, decision 6).

``AutoPanel(runner)`` shows one row per declaration of the Runner's device:

==============================  ===============================================
Declaration                     Row
==============================  ===============================================
settable ``float`` / ``int``    spin box with the device limits as range and the
                                unit as suffix, Set and (if readable) Read
``Choice``                      combo box showing the labels; the value is sent
``bool``                        check box
``str`` / ``Path``              line edit
read-only ``Parameter``         value label (polling refreshes it) and Read
with ``ramp``                   the Set button reads "Ramp"; progress bar and Stop
``ArrayParameter``              curve (1 axis) or image (2 axes) and Read
``MultiParameter``              one value label per component and Read
``Trigger``                     button
``@action``, standard actions   button; a long one shows busy and Stop
every device                    address, Connect / Disconnect, state line, log
==============================  ===============================================

Parameters are grouped in one group box per ``group`` (``None`` goes to
"Parameters", with the multi-parameters), rows sorted by ``order`` (rows with
an order first) and then by declaration order; ``hidden=True`` parameters get
no row. Arrays go to "Arrays"; triggers, actions and standard actions to
"Actions". Every readable row also shows the last value the device reported.
An editor is filled from the reads the Runner makes itself (after connect and
reset); polling and other reads update only the value label, so they never
overwrite what the user is typing.

Every panel call is asynchronous: a button submits an ``Operation`` with
``Source.PANEL`` to the Runner and returns. Values, state and log lines arrive
as events through a ``QtEventBridge`` on the GUI thread. A call that ends
without success is also logged from its future (through the same bridge),
unless the Runner already logged its reason. Nothing here waits on the Runner.

While a scan holds the device (``ScanAdmission`` event, or ``runner.in_scan``
when the panel is built), editors, Set buttons, triggers, actions, the address
and Connect / Disconnect are disabled; Read and Stop buttons stay enabled.

Stop buttons: a ramp's Stop calls ``runner.cancel(reason)``, which returns at
once and stops the ramp at its next step. A long action's Stop calls
``runner.force_stop()``, which blocks until the driver's ``stop_hardware()``
returns, so it runs on a separate daemon thread and reports through the
bridge.

Customizing: subclass and override ``build()``; call ``super().build()``
first, then ``add(widget, group)``, ``hide(name)`` and ``widget_for(name)``.
The parts of a row have object names ``<name>_editor``, ``<name>_set``,
``<name>_read``, ``<name>_value``, ``<name>_progress``, ``<name>_stop``,
``<name>_button`` and ``<name>_plot`` (``<component>_value`` for a
multi-parameter), for ``widget_for(name).findChild(...)``.
"""

import logging
import math
import threading
from collections import deque
from dataclasses import dataclass, field
from typing import Any, Callable

import numpy as np
import pyqtgraph as pg
from PyQt6 import QtCore, QtGui, QtWidgets

from zcore.devices import Choice, Unlimited
from zcore.events import (
    ERROR,
    INFO,
    WARNING,
    LogEntry,
    Progress,
    ScanAdmission,
    StateChanged,
    ValueChanged,
)
from zcore.runner import Kind, Operation, Source

from .device_log import append_device_log, configure_device_log
from .event_bridge import QtEventBridge
from .panel_changes import PAUSED_TEXT

logger = logging.getLogger(__name__)

DEFAULT_GROUP = "Parameters"
ARRAYS_GROUP = "Arrays"
ACTIONS_GROUP = "Actions"

# A spin box needs a finite range. A parameter declared unlimited("reason")
# gets this one; the Runner still writes whatever the user enters inside it.
UNLIMITED_FLOAT_RANGE = 1e9
INT_MIN, INT_MAX = -(2**31), 2**31 - 1
# Float editors keep this many decimals internally and show FLOAT_DIGITS
# significant digits, in scientific notation when small (1e-07 A), so a
# value far below 1e-6 can be shown and entered.
FLOAT_INTERNAL_DECIMALS = 15
FLOAT_DIGITS = 7
LOG_MIN_HEIGHT = 60  # px; the device log never collapses completely
SCREEN_FRACTION = 0.85  # a new panel is at most this share of the screen height
PROGRESS_STEPS = 1000

NO_VALUE = "—"
STANDARD_ACTION_LABELS = {"reset": "Reset", "self_test": "Self-test"}
CANCEL_REASON = "stopped from the panel"


def state_text(state: str) -> str:
    """How a device state is shown: "unknown" reads "state unknown"."""
    return "state unknown" if state == "unknown" else state


class _FloatSpinBox(QtWidgets.QDoubleSpinBox):
    """A float editor that shows significant digits (``1.5 V``,
    ``2.5e-07 A``) and accepts scientific notation."""

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setDecimals(FLOAT_INTERNAL_DECIMALS)
        # An arrow click changes the last significant digit, never a fixed
        # step of 1 (which would be 1 A on a current editor).
        self.setStepType(QtWidgets.QAbstractSpinBox.StepType.AdaptiveDecimalStepType)

    def textFromValue(self, value):
        return format(float(value), f".{FLOAT_DIGITS}g")

    def _number_text(self, text):
        text = text.strip()
        suffix = self.suffix().strip()
        if suffix and text.endswith(suffix):
            text = text[: -len(suffix)].strip()
        return text

    def valueFromText(self, text):
        try:
            return float(self._number_text(text))
        except ValueError:
            return self.value()

    def validate(self, text, position):
        number = self._number_text(text)
        try:
            value = float(number)
        except ValueError:
            partial = number in ("", "-", "+", ".", "-.", "+.") or (
                number[-1:] in ("e", "E", "-", "+") and number.rstrip("eE+-") != ""
            )
            state = QtGui.QValidator.State.Intermediate if partial else QtGui.QValidator.State.Invalid
            return state, text, position
        if not math.isfinite(value):
            return QtGui.QValidator.State.Invalid, text, position
        if self.minimum() <= value <= self.maximum():
            return QtGui.QValidator.State.Acceptable, text, position
        return QtGui.QValidator.State.Intermediate, text, position

    def fixup(self, text):
        return self.textFromValue(self.value()) + self.suffix()


@dataclass(eq=False)
class _Row:
    """The widgets of one declaration, so that events and ``hide`` find them."""

    name: str
    group: str
    field: QtWidgets.QWidget
    values: dict = field(default_factory=dict)  # readable name -> (QLabel, formatter)
    writes: list = field(default_factory=list)  # widgets disabled while the action runs
    scan_locked: bool = False  # the Runner refuses it during a scan (reset, self-test)
    fill: Callable | None = None  # fills the editor from a read by the Runner itself
    progress: QtWidgets.QProgressBar | None = None  # ramp progress
    plot: Callable | None = None  # array preview update
    busy: QtWidgets.QProgressBar | None = None  # long action running
    running: bool = False


@dataclass(frozen=True)
class _Finished:
    """A panel call's future completed; handed to the GUI thread by the bridge."""

    operation: Operation
    result: Any
    on_done: Callable | None


@dataclass(frozen=True)
class _ForceStopDone:
    level: str
    message: str


class AutoPanel(QtWidgets.QWidget):
    """Control panel for one device Runner. Create it on the GUI thread.

    ``runner`` provides ``spec``, ``name``, ``bus``, ``state``, ``in_scan``,
    ``submit(operation)``, ``cancel(reason)`` and ``force_stop()``.
    """

    # A setting was changed from this panel (see ``zui.panel_changes``).
    panel_changed = QtCore.pyqtSignal(str)

    def __init__(self, runner, parent=None):
        super().__init__(parent)
        self.runner = runner
        # Where this panel's parameter writes go: ``call(operation) ->
        # future``. The main window sets it to the channel service, whose
        # safety gate then checks them; while it is None they go to the
        # Runner, which checks the device limit itself.
        self.submit_write = None
        self.spec = runner.spec
        self._rows: dict[str, _Row] = {}
        self._value_index: dict[str, _Row] = {}  # readable name -> its row
        self._groups: dict[str, tuple[QtWidgets.QGroupBox, QtWidgets.QFormLayout]] = {}
        self._connection_writes: list[QtWidgets.QWidget] = []
        self._in_scan = False
        self._force_stopping = False
        self._recent_log = deque(maxlen=50)  # Runner log lines, to avoid logging a reason twice
        self._log_box = None
        self._layout = QtWidgets.QVBoxLayout(self)
        # Parameter groups scroll; the device log sits under a splitter handle,
        # so a long device still fits on the screen and the window can shrink.
        self._content = QtWidgets.QWidget()
        self._content_layout = QtWidgets.QVBoxLayout(self._content)
        self._content_layout.setContentsMargins(0, 0, 0, 0)
        self._content_layout.addStretch(1)
        self._scroll = QtWidgets.QScrollArea()
        self._scroll.setObjectName("parameters_scroll")
        self._scroll.setWidgetResizable(True)
        self._scroll.setFrameShape(QtWidgets.QFrame.Shape.NoFrame)
        self._scroll.setHorizontalScrollBarPolicy(QtCore.Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self._scroll.setWidget(self._content)
        self._splitter = QtWidgets.QSplitter(QtCore.Qt.Orientation.Vertical)
        self._splitter.setChildrenCollapsible(False)
        self._splitter.addWidget(self._scroll)
        self._splitter.setStretchFactor(0, 1)
        self._layout.addWidget(self._splitter, 1)

        self._bridge = QtEventBridge(runner.bus, parent=self)
        self._bridge.event.connect(self._on_item)

        self.build()
        self._fit_to_screen()
        state = runner.state
        self._show_state(getattr(state, "value", state), "")
        self._set_in_scan(bool(runner.in_scan))

    # --- customization API ---

    def build(self) -> None:
        """Construct the default widgets. A subclass that overrides this calls
        ``super().build()`` first and then adds or hides its own parts."""
        spec = self.spec
        self._build_connection()

        entries = []
        for index, (name, parameter) in enumerate(spec.parameters.items()):
            if parameter.hidden:
                continue
            key = (0, parameter.order, index) if parameter.order is not None else (1, 0, index)
            entries.append((key, parameter.group or DEFAULT_GROUP, name, self._parameter_row, parameter))
        for index, (name, multi) in enumerate(spec.multis.items(), start=len(spec.parameters)):
            key = (0, multi.order, index) if multi.order is not None else (1, 0, index)
            entries.append((key, multi.group or DEFAULT_GROUP, name, self._multi_row, multi))
        entries.sort(key=lambda entry: entry[0])
        for _key, group, name, make_row, declaration in entries:
            self._place(make_row(name, group, declaration), getattr(declaration, "doc", ""))

        for name, array in spec.arrays.items():
            self._place(self._array_row(name, array))

        for name, trigger in spec.triggers.items():
            operation = Operation.set(name, 1, source=Source.PANEL)
            self._place(self._action_row(name, "Trigger", trigger.long, operation))
        for name, marker in spec.actions.items():
            operation = Operation.call(name, source=Source.PANEL)
            self._place(self._action_row(name, marker.label, marker.long, operation))
        for name in spec.standard_actions:
            if name == "set_display":
                self._place(self._display_row())
            else:
                operation = Operation.call(name, source=Source.PANEL)
                row = self._action_row(name, STANDARD_ACTION_LABELS[name], False, operation)
                row.scan_locked = True
                self._place(row)

        self._build_log()

    def add(self, widget: QtWidgets.QWidget, group: str | None = None):
        """Add ``widget`` as a full-width row of ``group`` (created if needed;
        ``None`` is the default group). Returns the widget."""
        box, form = self._group(group or DEFAULT_GROUP)
        form.addRow(widget)
        box.show()
        self._fit_width()
        return widget

    def hide(self, name: str | None = None) -> None:
        """Remove the row of ``name`` (a declaration or action name), as if it
        were declared ``hidden=True``; its events are then ignored. Without a
        name this is ``QWidget.hide()``, so the panel itself can be hidden."""
        if name is None:
            super().hide()
            return
        row = self._rows.pop(name, None)
        if row is None:
            raise KeyError(f"{name!r} has no row in this panel")
        for readable in [name, *row.values]:
            if self._value_index.get(readable) is row:
                del self._value_index[readable]
        box, form = self._groups[row.group]
        form.removeRow(row.field)
        if form.rowCount() == 0:
            box.hide()

    def widget_for(self, name: str) -> QtWidgets.QWidget:
        """The row widget of ``name`` (a declaration or action name)."""
        row = self._rows.get(name)
        if row is None:
            raise KeyError(f"{name!r} has no row in this panel")
        return row.field

    def append_log(self, level: str, message: str) -> None:
        """Add one line to the device log (GUI thread only)."""
        append_device_log(self.log_view, level, message)

    @property
    def bridge(self) -> QtEventBridge:
        return self._bridge

    # --- building blocks ---

    def _build_connection(self):
        box = QtWidgets.QGroupBox("Connection")
        layout = QtWidgets.QHBoxLayout(box)
        layout.addWidget(QtWidgets.QLabel("Address"))
        if self.spec.connection.address is int:
            self.address_edit = QtWidgets.QSpinBox()
            self.address_edit.setRange(0, INT_MAX)
        else:
            self.address_edit = QtWidgets.QLineEdit()
            self.address_edit.setPlaceholderText("address")
        self.address_edit.setObjectName("address")
        self.address_edit.setMinimumWidth(180)
        self.connect_button = self._button("Connect", "connect", self._connect)
        self.disconnect_button = self._button(
            "Disconnect",
            "disconnect",
            lambda: self._submit(Operation.disconnect(source=Source.PANEL)),
        )
        self.state_label = QtWidgets.QLabel()
        self.state_label.setObjectName("state")
        self.state_label.setWordWrap(True)
        self.scan_label = QtWidgets.QLabel(PAUSED_TEXT)
        self.scan_label.setObjectName("scan_paused")
        self.scan_label.setVisible(False)
        for widget in (self.address_edit, self.connect_button, self.disconnect_button):
            layout.addWidget(widget)
        layout.addWidget(self.state_label, 1)
        layout.addWidget(self.scan_label)
        self._connection_writes = [self.address_edit, self.connect_button, self.disconnect_button]
        self._layout.insertWidget(0, box)

    def _build_log(self):
        self._log_box = QtWidgets.QGroupBox("Device log")
        layout = QtWidgets.QVBoxLayout(self._log_box)
        self.log_view = QtWidgets.QPlainTextEdit()
        self.log_view.setObjectName("device_log")
        configure_device_log(self.log_view)
        layout.addWidget(self.log_view)
        self.log_view.setMinimumHeight(LOG_MIN_HEIGHT)
        self._splitter.addWidget(self._log_box)
        self._splitter.setStretchFactor(1, 0)

    def _group(self, name):
        if name not in self._groups:
            box = QtWidgets.QGroupBox(name)
            form = QtWidgets.QFormLayout(box)
            # Before the trailing stretch, so groups stay packed at the top.
            self._content_layout.insertWidget(self._content_layout.count() - 1, box)
            self._groups[name] = (box, form)
        return self._groups[name]

    def _fit_width(self):
        """Make the scroll area wide enough that no row needs a horizontal
        scroll bar; only the vertical direction scrolls."""
        bar = self._scroll.verticalScrollBar().sizeHint().width()
        self._scroll.setMinimumWidth(self._content.minimumSizeHint().width() + bar)

    def _fit_to_screen(self):
        """Open at the height the rows need, but no taller than most of the
        screen; the rows scroll and the window can be resized freely."""
        self._fit_width()
        rows = self._content.sizeHint().height()
        log = self._log_box.sizeHint().height() if self._log_box is not None else 0
        wanted = self._layout.sizeHint().height() - self._scroll.sizeHint().height() + rows + log
        screen = self.screen() or QtWidgets.QApplication.primaryScreen()
        if screen is not None:
            wanted = min(wanted, int(screen.availableGeometry().height() * SCREEN_FRACTION))
        self.resize(max(self.sizeHint().width(), self._scroll.minimumWidth()), wanted)
        if self._log_box is not None:
            log_height = min(log, max(LOG_MIN_HEIGHT, wanted // 4))
            self._splitter.setSizes([max(1, wanted - log_height), log_height])

    def _place(self, row, doc=""):
        _box, form = self._group(row.group)
        label = QtWidgets.QLabel(row.name)
        if doc:
            label.setToolTip(doc)
        form.addRow(label, row.field)
        self._rows[row.name] = row
        self._value_index[row.name] = row
        for readable in row.values:
            self._value_index[readable] = row

    def _button(self, text, object_name, slot):
        button = QtWidgets.QPushButton(text)
        button.setObjectName(object_name)
        button.clicked.connect(lambda _checked=False: slot())
        return button

    def _value_label(self, object_name):
        label = QtWidgets.QLabel(NO_VALUE)
        label.setObjectName(object_name)
        label.setMinimumWidth(120)
        label.setTextInteractionFlags(QtCore.Qt.TextInteractionFlag.TextSelectableByMouse)
        return label

    @staticmethod
    def _row_layout(row_widget):
        layout = QtWidgets.QHBoxLayout(row_widget)
        layout.setContentsMargins(0, 0, 0, 0)
        return layout

    def _parameter_row(self, name, group, parameter):
        row = _Row(name, group, QtWidgets.QWidget())
        layout = self._row_layout(row.field)
        if parameter.is_settable:
            editor, value_of, fill = self._editor(parameter)
            editor.setObjectName(f"{name}_editor")
            text = "Ramp" if parameter.ramp is not None else "Set"
            set_button = self._button(text, f"{name}_set", lambda: self._write(name, value_of()))
            layout.addWidget(editor)
            layout.addWidget(set_button)
            row.writes += [editor, set_button]
            row.fill = fill
        if parameter.is_readable:
            layout.addWidget(self._button("Read", f"{name}_read", lambda: self._read(name)))
            label = self._value_label(f"{name}_value")
            layout.addWidget(label, 1)
            choice = parameter.dtype if isinstance(parameter.dtype, Choice) else None
            row.values[name] = (label, _formatter(parameter.unit, choice))
        else:
            layout.addStretch(1)
        if parameter.ramp is not None:
            row.progress = QtWidgets.QProgressBar()
            row.progress.setObjectName(f"{name}_progress")
            row.progress.setRange(0, PROGRESS_STEPS)
            row.progress.setValue(0)
            row.progress.setMaximumWidth(140)
            layout.addWidget(row.progress)
            layout.addWidget(self._button("Stop", f"{name}_stop", self._cancel))
        return row

    def _editor(self, parameter):
        """``(widget, value_of, fill)`` for a settable parameter."""
        dtype = parameter.dtype
        if isinstance(dtype, Choice):
            combo = QtWidgets.QComboBox()
            for label, value in dtype.options:
                combo.addItem(label, value)

            def fill(value):
                index = combo.findData(value)
                if index >= 0:
                    combo.setCurrentIndex(index)

            return combo, combo.currentData, fill
        if dtype is bool:
            box = QtWidgets.QCheckBox()
            return box, box.isChecked, lambda value: box.setChecked(bool(value))
        if dtype in (float, int):
            limits = parameter.limits
            if dtype is int:
                spin = QtWidgets.QSpinBox()
                if isinstance(limits, Unlimited):
                    low, high = INT_MIN, INT_MAX
                else:
                    low, high = max(INT_MIN, math.ceil(limits[0])), min(INT_MAX, math.floor(limits[1]))
                convert = int
            else:
                spin = _FloatSpinBox()
                if isinstance(limits, Unlimited):
                    low, high = -UNLIMITED_FLOAT_RANGE, UNLIMITED_FLOAT_RANGE
                else:
                    low, high = limits
                convert = float
            spin.setRange(low, high)
            if parameter.unit:
                spin.setSuffix(f" {parameter.unit}")
            spin.setMinimumWidth(160)
            return spin, spin.value, lambda value: spin.setValue(convert(value))
        # str and Path: the Runner accepts a str for a Path.
        edit = QtWidgets.QLineEdit()
        edit.setMinimumWidth(160)
        return edit, edit.text, lambda value: edit.setText(str(value))

    def _multi_row(self, name, group, multi):
        row = _Row(name, group, QtWidgets.QWidget())
        layout = self._row_layout(row.field)
        layout.addWidget(self._button("Read", f"{name}_read", lambda: self._read(name)))
        for component in multi.components:
            layout.addWidget(QtWidgets.QLabel(f"{component}:"))
            label = self._value_label(f"{component}_value")
            layout.addWidget(label)
            row.values[component] = (label, _formatter(multi.unit_of(component)))
        layout.addStretch(1)
        return row

    def _array_row(self, name, array):
        row = _Row(name, ARRAYS_GROUP, QtWidgets.QWidget())
        layout = QtWidgets.QVBoxLayout(row.field)
        layout.setContentsMargins(0, 0, 0, 0)
        plot = pg.PlotWidget()
        plot.setObjectName(f"{name}_plot")
        plot.setMinimumHeight(180)
        plot.setMaximumHeight(240)
        if len(array.axes) == 1:
            curve = plot.plot()
            plot.setLabel("bottom", array.axes[0])
            plot.setLabel("left", name, units=array.unit)
            row.plot = lambda value: curve.setData(np.asarray(value, dtype=float))
        else:
            image = pg.ImageItem(axisOrder="row-major")
            plot.addItem(image)
            plot.setLabel("left", array.axes[0])
            plot.setLabel("bottom", array.axes[1])
            row.plot = lambda value: image.setImage(np.asarray(value, dtype=float))
        layout.addWidget(plot)
        buttons = QtWidgets.QHBoxLayout()
        buttons.addWidget(self._button("Read", f"{name}_read", lambda: self._read(name)))
        buttons.addStretch(1)
        layout.addLayout(buttons)
        return row

    def _action_row(self, name, text, long, operation):
        row = _Row(name, ACTIONS_GROUP, QtWidgets.QWidget())
        layout = self._row_layout(row.field)
        button = self._button(text, f"{name}_button", lambda: self._run_action(row, operation))
        layout.addWidget(button)
        row.writes.append(button)
        if long:
            row.busy = QtWidgets.QProgressBar()
            row.busy.setObjectName(f"{name}_busy")
            row.busy.setRange(0, 0)  # indeterminate: "busy"
            row.busy.setMaximumWidth(140)
            row.busy.setVisible(False)
            layout.addWidget(row.busy)
            layout.addWidget(self._button("Stop", f"{name}_stop", self._force_stop))
        layout.addStretch(1)
        return row

    def _display_row(self):
        row = _Row("set_display", ACTIONS_GROUP, QtWidgets.QWidget())
        layout = self._row_layout(row.field)
        for text, on in (("Display on", True), ("Display off", False)):
            operation = Operation.call("set_display", on, source=Source.PANEL)
            object_name = f"set_display_{'on' if on else 'off'}"
            button = self._button(text, object_name, lambda op=operation: self._submit(op))
            layout.addWidget(button)
            row.writes.append(button)
        layout.addStretch(1)
        return row

    # --- panel calls (GUI thread; none of them waits) ---

    def _submit(self, operation, on_done=None):
        """Submit to the Runner and return at once. The future's result comes
        back to the GUI thread through the bridge."""
        description = operation.describe()
        try:
            if operation.kind is Kind.SET and self.submit_write is not None:
                future = self.submit_write(operation)
            else:
                future = self.runner.submit(operation)
        except Exception as exc:
            self.append_log(ERROR, f"{description} not submitted: {type(exc).__name__}: {exc}")
            if on_done is not None:
                on_done(None)
            return None
        post = self._bridge.post
        future.add_done_callback(lambda done: post(_Finished(operation, done.result(), on_done)))
        return future

    def _read(self, name):
        self._submit(Operation.get(name, source=Source.PANEL))

    def _write(self, name, value):
        row = self._rows.get(name)
        if row is not None and row.progress is not None:
            row.progress.setValue(0)
        self._submit(Operation.set(name, value, source=Source.PANEL))

    def _connect(self):
        address = self.address_edit.value() if self.spec.connection.address is int else self.address_edit.text().strip()
        if address == "":
            self.append_log(WARNING, "Enter an address before connecting")
            return
        self._submit(Operation.connect(address, source=Source.PANEL))

    def _run_action(self, row, operation):
        if row.busy is None:
            self._submit(operation)
            return
        row.running = True
        row.busy.setVisible(True)
        self._apply_enabled()

        def done(_result, row=row):
            row.running = False
            row.busy.setVisible(False)
            self._apply_enabled()

        self._submit(operation, on_done=done)

    def _cancel(self):
        """Ramp Stop: ``cancel`` returns at once; the ramp stops at its next step."""
        try:
            self.runner.cancel(CANCEL_REASON)
        except Exception as exc:
            self.append_log(ERROR, f"Stop failed: {type(exc).__name__}: {exc}")

    def _force_stop(self):
        """Long-action Stop: ``force_stop`` blocks, so it runs on its own thread."""
        if self._force_stopping:
            self.append_log(INFO, "Force stop is already in progress")
            return
        self._force_stopping = True
        self.append_log(WARNING, "Force stop requested from the panel")
        threading.Thread(
            target=_force_stop_worker,
            args=(self.runner, self._bridge.post),
            name=f"zmeter-panel-force-stop-{self.runner.name}",
            daemon=True,
        ).start()

    # --- events (GUI thread) ---

    def _on_item(self, item):
        # An exception escaping a PyQt slot can end the application, so every
        # item is handled behind this guard.
        try:
            if isinstance(item, _Finished):
                self._on_finished(item)
            elif isinstance(item, _ForceStopDone):
                self._force_stopping = False
                self.append_log(item.level, item.message)
            elif getattr(item, "device", None) != self.runner.name:
                return
            elif isinstance(item, ValueChanged):
                self._on_value(item.name, item.value, item.source)
            elif isinstance(item, Progress):
                self._on_progress(item)
            elif isinstance(item, StateChanged):
                self._on_state(item)
            elif isinstance(item, LogEntry):
                self._recent_log.append(item.message)
                self.append_log(item.level, item.message)
            elif isinstance(item, ScanAdmission):
                self._set_in_scan(item.in_scan)
        except Exception:
            logger.exception("AutoPanel of %s failed to handle %r", self.runner.name, item)

    def _on_finished(self, item):
        if item.on_done is not None:
            item.on_done(item.result)
        result = item.result
        if result.is_ok:
            text = self._change_text(item.operation)
            if text:
                self.panel_changed.emit(text)
            return
        reason = result.reason
        if reason and any(reason in message for message in self._recent_log):
            return  # the Runner has logged it already
        self.append_log(
            WARNING, f"{item.operation.describe()}: {result.status.value}" + (f": {reason}" if reason else "")
        )

    def _change_text(self, operation):
        """The change a finished panel call made, or an empty text (a read)."""
        name = operation.name
        if operation.kind is Kind.SET and name in self.spec.parameters:
            parameter = self.spec.parameters[name]
            choice = parameter.dtype if isinstance(parameter.dtype, Choice) else None
            value = _formatter(parameter.unit, choice)(operation.value)
            return f"{name.replace('_', ' ')} changed to {value}"
        if operation.kind in (Kind.SET, Kind.CALL):  # a trigger or an action
            return " ".join([name.replace("_", " "), *map(str, operation.args)])
        return ""

    def _on_value(self, name, value, source):
        row = self._value_index.get(name)
        if row is None:
            return
        entry = row.values.get(name)
        if entry is not None:
            label, format_value = entry
            label.setText(format_value(value))
        if name == row.name:
            if row.plot is not None:
                row.plot(value)
            if row.fill is not None and source == Source.RUNNER.value:
                row.fill(value)

    def _on_progress(self, event):
        row = self._rows.get(event.name)
        if row is None:
            return
        if row.progress is not None:
            fraction = min(max(float(event.fraction), 0.0), 1.0)
            row.progress.setValue(round(fraction * PROGRESS_STEPS))
        entry = row.values.get(event.name)
        if entry is not None:
            label, format_value = entry
            label.setText(format_value(event.value))

    def _on_state(self, event):
        self._show_state(event.state, event.reason)
        if event.state in ("unknown", "error"):
            level = ERROR if event.state == "error" else WARNING
            detail = f": {event.reason}" if event.reason else ""
            self.append_log(level, f"State {state_text(event.state)}{detail}")

    def _show_state(self, state, reason):
        text = f"State: {state_text(state)}"
        if reason:
            text += f" ({reason})"
        # The verified identity of a connected device (ADR 005); empty while
        # disconnected.
        identity = getattr(self.runner, "identity", "")
        if identity and state not in ("disconnected", "connecting", "error"):
            text += f" | Identity: {identity}"
        self.state_label.setText(text)

    def _set_in_scan(self, in_scan):
        self._in_scan = in_scan
        self.scan_label.setVisible(in_scan)
        self._apply_enabled()

    def _apply_enabled(self):
        free = not self._in_scan
        for widget in self._connection_writes:
            widget.setEnabled(free)
        for row in self._rows.values():
            for widget in row.writes:
                widget.setEnabled(not row.running and (free or not row.scan_locked))


def _force_stop_worker(runner, post):
    """Runs on a daemon thread; touches no widget and reports through ``post``."""
    try:
        report = runner.force_stop()
    except Exception as exc:
        post(_ForceStopDone(ERROR, f"Force stop failed: {type(exc).__name__}: {exc}"))
    else:
        parts = [f"stop_hardware: {report.hardware.status.value}"]
        if report.stopped:
            parts.append("ramps stopped at " + ", ".join(f"{n}={v!r}" for n, v in report.stopped.items()))
        if not report.quiesced:
            parts.append("a driver call did not end in time")
        if report.safe is not None:
            parts.append("safe values queued")
        post(_ForceStopDone(INFO if report.hardware.is_ok else WARNING, "Force stop done: " + "; ".join(parts)))


def _formatter(unit=None, choice=None):
    """A function that shows a value with its unit, or a Choice value by its label."""
    labels = {value: label for label, value in choice.options} if choice is not None else {}

    def format_value(value):
        if choice is not None:
            try:
                return labels.get(value, str(value))
            except TypeError:  # unhashable value
                return str(value)
        text = f"{value:.6g}" if isinstance(value, float) else str(value)
        return f"{text} {unit}" if unit else text

    return format_value
