"""The scan settings popup of one device (phase 2 PR 7).

Two tables:

* **Control channels**: Use in scans, channel, unit, default range (the
  driver's maximum range, read-only) and the scan range (low, high). An
  empty bound means the default range.
* **Readout channels**: Use in scans, channel, unit.

The Device Manager and the main window's Scan Range window open it. While a
scan runs, the ticks of the channels it uses and the scan ranges of those it
writes are read-only (``in_use``); while ZMeter closes (``closed``) everything
is.

"Set all to default" empties every scan range, so each control channel uses
its default range. Closing the popup (Cancel, Esc or the window's close
button) with changes that are not applied asks Apply / Discard / Keep
editing.

The popup only edits values; the caller applies ``scan_ranges()`` and
``scan_channels()`` to the Session.
"""

from __future__ import annotations

from collections.abc import Mapping

from PyQt6 import QtCore, QtWidgets

from zcore.device_config import ScanChannels, ScanRange
from zcore.scan_settings import (
    DeviceChannels,
    scan_channels_from_ticks,
    scan_range_from_text,
    ticked,
)

USE_COLUMN, CHANNEL_COLUMN, UNIT_COLUMN, DEFAULT_COLUMN, LOW_COLUMN, HIGH_COLUMN = range(6)
CONTROL_COLUMNS = ("Use in scans", "Channel", "Unit", "Default range", "Scan low", "Scan high")
READOUT_COLUMNS = ("Use in scans", "Channel", "Unit")

CONTROL, READOUT = "control", "readout"

APPLY, DISCARD, KEEP_EDITING = "apply", "discard", "keep_editing"


def _bound_text(value) -> str:
    return "" if value is None else f"{value:g}"


def _read_only_item(text: str) -> QtWidgets.QTableWidgetItem:
    item = QtWidgets.QTableWidgetItem(text)
    item.setFlags(item.flags() & ~QtCore.Qt.ItemFlag.ItemIsEditable)
    return item


class ScanSettingsDialog(QtWidgets.QDialog):
    """See the module docstring."""

    def __init__(
        self,
        device: str,
        channels: DeviceChannels,
        *,
        scan_ranges: Mapping[str, ScanRange],
        scan_channels: ScanChannels | None,
        closed: tuple[str, ...] = (),
        in_use: tuple[Mapping[str, str], Mapping[str, str]] = ({}, {}),
        parent=None,
    ):
        super().__init__(parent)
        self.device = device
        self.channels = channels
        self._initial_ranges = dict(scan_ranges)
        self._initial_channels = scan_channels
        self._ranges: dict[str, ScanRange | None] = {}
        self._problem = ""
        # Why nothing can be changed ("" when it can); the note at the top and
        # the tooltip of each greyed-out control.
        self._locked = ""
        if channels.problem:
            self._locked = f"Nothing can be changed here: {channels.problem}."
        elif closed:
            self._locked = f"Nothing can be changed now: {', '.join(closed)}."
        # {kind: {channel: the running scan that uses it}}
        self._in_use = dict(zip((CONTROL, READOUT), in_use))
        self.editable = not self._locked

        self.setWindowTitle(f"Scan settings: {device}")
        self.resize(760, 560)
        layout = QtWidgets.QVBoxLayout(self)

        notes = [self._locked] if self._locked else []
        users = sorted({user for used in self._in_use.values() for user in used.values()})
        if users and not self._locked:
            notes.append(f"Greyed-out channels are used by {', '.join(users)} and can be changed when it ends.")
        kept = sorted(set(self._initial_ranges) - set(channels.control_names))
        if kept and not channels.problem:
            notes.append(f"Kept unchanged: scan ranges of channels this driver does not offer ({', '.join(kept)}).")
        self.note_label = QtWidgets.QLabel("\n".join(notes), self)
        self.note_label.setWordWrap(True)
        self.note_label.setVisible(bool(notes))
        layout.addWidget(self.note_label)

        layout.addWidget(self._heading("Control channels", CONTROL))
        self.control_table = self._build_control_table()
        layout.addWidget(self.control_table, 3)
        layout.addWidget(self._heading("Readout channels", READOUT))
        self.readout_table = self._build_readout_table()
        layout.addWidget(self.readout_table, 2)

        self.problem_label = QtWidgets.QLabel(self)
        self.problem_label.setStyleSheet("color: #b00020;")
        self.problem_label.setWordWrap(True)
        layout.addWidget(self.problem_label)

        self.buttons = QtWidgets.QDialogButtonBox(
            QtWidgets.QDialogButtonBox.StandardButton.Ok | QtWidgets.QDialogButtonBox.StandardButton.Cancel,
            self,
        )
        self.buttons.accepted.connect(self.accept)
        self.buttons.rejected.connect(self.reject)
        layout.addWidget(self.buttons)
        self._validate()
        self._initial_state = self._state()

    # --- layout -------------------------------------------------------------

    def _heading(self, text: str, kind: str) -> QtWidgets.QWidget:
        box = QtWidgets.QWidget(self)
        row = QtWidgets.QHBoxLayout(box)
        row.setContentsMargins(0, 6, 0, 0)
        label = QtWidgets.QLabel(f"<b>{text}</b>", box)
        row.addWidget(label)
        row.addStretch(1)
        for title, state in (("Use all", True), ("Use none", False)):
            button = QtWidgets.QPushButton(title, box)
            button.setEnabled(self.editable)
            button.setToolTip(self._locked)
            button.clicked.connect(lambda _=False, k=kind, s=state: self.set_all_ticks(k, s))
            row.addWidget(button)
        if kind == CONTROL:
            self.default_button = QtWidgets.QPushButton("Set all to default", box)
            self.default_button.setEnabled(self.editable and bool(self.channels.controls))
            if self._locked:
                self.default_button.setToolTip(self._locked)
            elif not self.channels.controls:
                self.default_button.setToolTip("This device has no control channels.")
            else:
                self.default_button.setToolTip("Empty every scan range, so each channel uses its default range")
            self.default_button.clicked.connect(self.set_all_to_default)
            row.addWidget(self.default_button)
        return box

    def _lock_of(self, kind: str, name: str) -> str:
        """Why this channel cannot be changed now, "" when it can."""
        user = self._in_use[kind].get(name)
        return self._locked or (f"Used by {user}. It can be changed when that ends." if user else "")

    def _tick_item(self, kind: str, name: str, checked: bool) -> QtWidgets.QTableWidgetItem:
        item = QtWidgets.QTableWidgetItem()
        lock = self._lock_of(kind, name)
        flags = QtCore.Qt.ItemFlag.ItemIsUserCheckable
        if self._locked or not lock:
            flags |= QtCore.Qt.ItemFlag.ItemIsEnabled
        if self._locked:
            flags &= ~QtCore.Qt.ItemFlag.ItemIsUserCheckable
        item.setFlags(flags)
        item.setToolTip(lock)
        item.setCheckState(QtCore.Qt.CheckState.Checked if checked else QtCore.Qt.CheckState.Unchecked)
        return item

    def _build_control_table(self) -> QtWidgets.QTableWidget:
        controls = self.channels.controls
        table = QtWidgets.QTableWidget(len(controls), len(CONTROL_COLUMNS), self)
        table.setHorizontalHeaderLabels(CONTROL_COLUMNS)
        table.verticalHeader().setVisible(False)
        table.setSelectionMode(QtWidgets.QAbstractItemView.SelectionMode.NoSelection)
        used = set(ticked(self._initial_channels, CONTROL, self.channels.control_names))
        for row, channel in enumerate(controls):
            table.setItem(row, USE_COLUMN, self._tick_item(CONTROL, channel.name, channel.name in used))
            table.setItem(row, CHANNEL_COLUMN, _read_only_item(channel.name))
            table.setItem(row, UNIT_COLUMN, _read_only_item(channel.unit))
            default_item = _read_only_item(channel.max_range_text())
            default_item.setToolTip("The driver's maximum range; used where the scan range is empty")
            table.setItem(row, DEFAULT_COLUMN, default_item)
            current = self._initial_ranges.get(channel.name)
            for column, value in (
                (LOW_COLUMN, None if current is None else current.low),
                (HIGH_COLUMN, None if current is None else current.high),
            ):
                edit = QtWidgets.QLineEdit(_bound_text(value), table)
                edit.setPlaceholderText("default")
                lock = self._lock_of(CONTROL, channel.name)
                edit.setReadOnly(bool(lock))
                edit.setToolTip(lock)
                edit.setEnabled(bool(self._locked) or not lock)
                edit.textChanged.connect(self._validate)
                table.setCellWidget(row, column, edit)
        table.resizeColumnsToContents()
        table.horizontalHeader().setSectionResizeMode(CHANNEL_COLUMN, QtWidgets.QHeaderView.ResizeMode.Stretch)
        return table

    def _build_readout_table(self) -> QtWidgets.QTableWidget:
        readouts = self.channels.readouts
        table = QtWidgets.QTableWidget(len(readouts), len(READOUT_COLUMNS), self)
        table.setHorizontalHeaderLabels(READOUT_COLUMNS)
        table.verticalHeader().setVisible(False)
        table.setSelectionMode(QtWidgets.QAbstractItemView.SelectionMode.NoSelection)
        used = set(ticked(self._initial_channels, READOUT, self.channels.readout_names))
        for row, channel in enumerate(readouts):
            table.setItem(row, USE_COLUMN, self._tick_item(READOUT, channel.name, channel.name in used))
            table.setItem(row, CHANNEL_COLUMN, _read_only_item(channel.name))
            table.setItem(row, UNIT_COLUMN, _read_only_item(channel.unit))
        table.resizeColumnsToContents()
        table.horizontalHeader().setSectionResizeMode(CHANNEL_COLUMN, QtWidgets.QHeaderView.ResizeMode.Stretch)
        return table

    # --- editing (tests use these too) ------------------------------------------

    def _table(self, kind: str) -> QtWidgets.QTableWidget:
        return self.control_table if kind == CONTROL else self.readout_table

    def _names(self, kind: str) -> tuple[str, ...]:
        return self.channels.control_names if kind == CONTROL else self.channels.readout_names

    def ticked_names(self, kind: str) -> tuple[str, ...]:
        table = self._table(kind)
        return tuple(
            name
            for row, name in enumerate(self._names(kind))
            if table.item(row, USE_COLUMN).checkState() == QtCore.Qt.CheckState.Checked
        )

    def _require_unlocked(self, kind: str, name: str) -> None:
        lock = self._lock_of(kind, name)
        if lock:
            raise RuntimeError(lock)

    def set_tick(self, kind: str, name: str, used: bool) -> None:
        self._require_unlocked(kind, name)
        row = self._names(kind).index(name)
        self._table(kind).item(row, USE_COLUMN).setCheckState(
            QtCore.Qt.CheckState.Checked if used else QtCore.Qt.CheckState.Unchecked
        )

    def set_all_ticks(self, kind: str, used: bool) -> None:
        for name in self._names(kind):
            if not self._lock_of(kind, name):
                self.set_tick(kind, name, used)

    def range_edits(self, name: str) -> tuple[QtWidgets.QLineEdit, QtWidgets.QLineEdit]:
        row = self.channels.control_names.index(name)
        table = self.control_table
        return table.cellWidget(row, LOW_COLUMN), table.cellWidget(row, HIGH_COLUMN)

    def set_range(self, name: str, low: str, high: str) -> None:
        self._require_unlocked(CONTROL, name)
        low_edit, high_edit = self.range_edits(name)
        low_edit.setText(low)
        high_edit.setText(high)

    def set_all_to_default(self) -> None:
        """Empty every scan range: each channel then uses its default range."""
        if not self.editable:
            raise RuntimeError("the scan settings are read-only now")
        for name in self.channels.control_names:
            for edit in self.range_edits(name) if not self._lock_of(CONTROL, name) else ():
                edit.setText("")

    # --- unsaved changes ----------------------------------------------------------

    def _state(self) -> tuple:
        ticks = tuple(self.ticked_names(CONTROL)) + ("|",) + tuple(self.ticked_names(READOUT))
        texts = tuple(
            edit.text().strip() for name in self.channels.control_names for edit in self.range_edits(name)
        )
        return ticks, texts

    def has_changes(self) -> bool:
        """True when a tick or a scan range differs from what the popup
        opened with."""
        if not self.editable:
            return False
        return self._state() != self._initial_state

    def ask(self, title: str, text: str, choices, default: str) -> str:
        """Ask one question; ``choices`` are ``(key, button text)``. Tests
        replace this."""
        box = QtWidgets.QMessageBox(self)
        box.setWindowTitle(title)
        box.setText(text)
        buttons = {}
        for key, label in choices:
            role = (
                QtWidgets.QMessageBox.ButtonRole.RejectRole
                if key == KEEP_EDITING
                else QtWidgets.QMessageBox.ButtonRole.AcceptRole
            )
            button = box.addButton(label, role)
            buttons[button] = key
            if key == default:
                box.setDefaultButton(button)
        box.exec()
        return buttons.get(box.clickedButton(), KEEP_EDITING)

    def reject(self) -> None:
        """Cancel, Esc and the close button: ask before dropping changes."""
        if self.has_changes():
            answer = self.ask(
                "Unsaved scan settings",
                f"The scan settings of {self.device} have changes that are not applied.",
                ((APPLY, "Apply"), (DISCARD, "Discard"), (KEEP_EDITING, "Keep editing")),
                APPLY,
            )
            if answer == APPLY:
                self.accept()  # stays open when a scan range is not valid
                return
            if answer != DISCARD:
                return
        super().reject()

    # --- result -----------------------------------------------------------------

    def problem(self) -> str:
        return self._problem

    def _validate(self) -> None:
        ranges: dict[str, ScanRange | None] = {}
        problems = []
        for channel in self.channels.controls:
            low_edit, high_edit = self.range_edits(channel.name)
            try:
                ranges[channel.name] = scan_range_from_text(low_edit.text(), high_edit.text(), channel)
                bad = False
            except ValueError as exc:
                problems.append(f"{channel.name}: {exc}")
                bad = True
            for edit in (low_edit, high_edit):
                edit.setStyleSheet("background: #ffd6d6;" if bad else "")
        self._ranges = ranges
        self._problem = "; ".join(problems)
        self.problem_label.setText(self._problem)
        ok = self.buttons.button(QtWidgets.QDialogButtonBox.StandardButton.Ok)
        ok.setEnabled(not problems)
        ok.setToolTip(self._problem)  # why OK is greyed out

    def accept(self) -> None:
        self._validate()
        if self._problem:
            return
        super().accept()

    def scan_ranges(self) -> dict[str, ScanRange]:
        """Scan ranges to store: the edited ones, plus the stored ranges of
        channels the driver does not offer (kept unchanged)."""
        if self.channels.problem:
            return dict(self._initial_ranges)
        result = {
            name: scan_range
            for name, scan_range in self._initial_ranges.items()
            if name not in self.channels.control_names
        }
        for name in self.channels.control_names:
            scan_range = self._ranges.get(name)
            if scan_range is not None:
                result[name] = scan_range
        return result

    def scan_channels(self) -> ScanChannels | None:
        if not self.editable:
            return self._initial_channels
        return scan_channels_from_ticks(
            self.channels,
            self.ticked_names(CONTROL),
            self.ticked_names(READOUT),
            previous=self._initial_channels,
        )
