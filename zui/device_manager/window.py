"""The Device Manager window (ADR 005, decisions 1, 3 and 4).

The window is a view of a ``zcore.session.Session``: every button calls a
Session operation and the table follows the Session's events. It imports
only ``zcore`` and Qt; the start code injects what needs ``core``:

* ``search``: a callable returning a ``SearchResult`` (Search lists only; it
  runs off the GUI thread),
* ``open_panel(name)``: shows a device's own window,
* ``import_workbook(path)``: reads a ``device_config.xlsx`` into an import
  object for the import list,
* ``channel_info(name)``: the ``DeviceChannels`` of a built device, for its
  scan settings popup ("Use in scans" ticks and scan ranges).

Working-file model: ``working_path`` is the file that the automatic saves
on Enter ZMeter and on Quit write; there is no Save button. Load... only
reads the chosen file and replaces the list (it asks Save / Discard / Cancel
first when the list has unsaved changes); Save as... writes a copy.

After Enter ZMeter the window closes and the main window's Device Manager
button opens it again: it shows the status, connects and disconnects, and
while no scan and no queue runs it adds devices and changes scan settings
("Use in scans" ticks, scan ranges). Each such change is saved at once.
Remove, rename, Load and a new address are not possible any more.

The window opens maximized (``start_zmeter.py``); its normal size is about
1700 x 870, smaller on a small screen. The column widths follow the window
until the operator drags one.

The name of each row is a text box (``name_box.py``) that applies on Enter or
when it is left, until Enter ZMeter. A name that is empty, not valid or that
repeats another name is marked red, while it is typed and in rows loaded from
a file.

Move up and Move down move the selected row, connected or not, and send
nothing to the device. The order is saved with the list, and the main window
shows its device buttons and channel menus in it. Both buttons go away at
Enter ZMeter.

Enter ZMeter saves, freezes the Session and emits ``entered``; the start
code builds the main window from the same devices. It connects nothing. It
is refused (button greyed out, with the device names in its tooltip) while
a device is still connecting, so no connect ends after the main window
opened. That covers a connect started in this window and, for a declarative
device, one started in the device's own panel (``connect_running``).

Messages: a refused or ignored action writes one plain sentence to the log
pane at the bottom of the window, and a control that is greyed out says why
in its tooltip.
"""

from __future__ import annotations

import threading
import time
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path

from PyQt6 import QtCore, QtGui, QtWidgets

from zcore.device_config import (
    DeviceConfigFileError,
    DriverInfo,
    FoundAddress,
    KnownAddress,
    SearchResult,
    address_choices,
    default_address,
    load_device_config,
    loaded_name_problem,
    new_name_problem,
    save_device_config,
)
from zcore.events import LogEntry, StateChanged
from zcore.scan_settings import DeviceChannels
from zcore.session import (
    CONNECTED_STATUSES,
    LIVE_STATUSES,
    DeviceListChanged,
    ScanSettingsChanged,
    DeviceStatus,
    DeviceStatusChanged,
    Session,
    SessionDevice,
    SessionError,
    SessionFrozen,
)
from zui.device_log import append_device_log, configure_device_log
from zui.event_bridge import QtEventBridge

from .add_dialog import AddDeviceDialog
from .address_box import AddressBox, style_status
from .import_dialog import ImportDialog
from .name_box import NameBox
from .scan_settings_popup import ScanSettingsDialog

NAME_COLUMN, DRIVER_COLUMN, ADDRESS_COLUMN, IDENTITY_COLUMN, STATUS_COLUMN, ACTIONS_COLUMN = range(6)
COLUMNS = ("Name", "Driver", "Address", "Identity", "Status", "Actions")

SAVE, DISCARD, CANCEL, YES, NO = "save", "discard", "cancel", "yes", "no"
IMPORT, PREVIOUS, EMPTY = "import", "previous", "empty"

RENAME_WARNING = (
    "Saved scans, queue files, Shift Compensation mappings and artificial channel "
    "formulas that use the old name will not find the device."
)

RENAME_TIP = "Type a new name and press Enter, or click elsewhere. Esc restores it."

SEARCH_TOOLTIP = (
    "List VISA resources, COM ports, Kinesis serials and NI devices. "
    "Sends nothing to any instrument and opens no port."
)
SCAN_SETTINGS_TOOLTIP = "Channels used in scans and their scan ranges"
LIST_FIXED = "After Enter ZMeter devices can only be added. Use Disconnect to stop using one."
ADDRESS_FIXED = "The address is fixed after Enter ZMeter. The device's panel can connect at another one."
# How the Session words the reason of a disconnect that failed.
DISCONNECT_FAILED = "disconnect failed:"

MOVE_TIP = "Move the selected device one row {where}. A connected device stays connected."
MOVE_NO_SELECTION = "Click a device's row first."

# The window's normal size, before it is fitted to the screen.
WINDOW_SIZE = QtCore.QSize(1700, 870)
# How Name, Driver, Address and Identity share the width that Status and
# Actions leave (their parts of the table in the owner's screenshot), and the
# narrowest width of each.
COLUMN_SHARES = {NAME_COLUMN: 17.5, DRIVER_COLUMN: 11.0, ADDRESS_COLUMN: 25.0, IDENTITY_COLUMN: 21.6}
COLUMN_MINIMUMS = {NAME_COLUMN: 130, DRIVER_COLUMN: 80, ADDRESS_COLUMN: 150, IDENTITY_COLUMN: 80}


def default_window_rect(available: QtCore.QRect) -> QtCore.QRect:
    """The normal window: ``WINDOW_SIZE``, made smaller to fit the free screen
    area ``available`` with its title bar, in the middle of it."""
    size = WINDOW_SIZE.boundedTo(QtCore.QSize(available.width() - 40, available.height() - 80))
    rect = QtCore.QRect(QtCore.QPoint(0, 0), size)
    rect.moveCenter(available.center())
    return rect


def _status_text(status: str) -> str:
    return status[:1].upper() + status[1:] if status else ""


def _names_text(names: Sequence[str]) -> str:
    """``a``, ``a and b`` or ``a, b and c``."""
    names = list(names)
    if len(names) < 2:
        return "".join(names)
    return f"{', '.join(names[:-1])} and {names[-1]}"


def _sentence(text: str) -> str:
    text = str(text).strip()
    return text if text.endswith((".", "!", "?")) else f"{text}."


class _DeviceTable(QtWidgets.QTableWidget):
    """The table, which says when its width changed."""

    resized = QtCore.pyqtSignal()

    def show_selected(self, row: int) -> None:
        """Select ``row`` and leave the keyboard focus alone. ``selectRow``
        also makes the row's first cell the current one, and Qt then moves the
        focus into the name box there. With a click on an address box the two
        boxes took the focus from each other until ZMeter crashed."""
        flags = QtCore.QItemSelectionModel.SelectionFlag
        self.selectionModel().select(
            self.model().index(row, STATUS_COLUMN), flags.ClearAndSelect | flags.Rows
        )

    def resizeEvent(self, event):  # noqa: N802 - Qt name
        super().resizeEvent(event)
        self.resized.emit()


class _RowPicker(QtCore.QObject):
    """Selects a row when the operator clicks or tabs into one of its boxes
    or buttons, greyed out or not. The table itself sees only the clicks
    between them."""

    def __init__(self, table: _DeviceTable, row: int, widgets, parent: QtCore.QObject):
        super().__init__(parent)
        self._table = table
        self._row = row
        for widget in widgets:
            widget.installEventFilter(self)

    def eventFilter(self, _widget, event):  # noqa: N802 - Qt name
        if event.type() in (QtCore.QEvent.Type.MouseButtonPress, QtCore.QEvent.Type.FocusIn):
            self._table.show_selected(self._row)
        return False


class _RowActions(QtWidgets.QWidget):
    def __init__(self, parent=None):
        super().__init__(parent)
        layout = QtWidgets.QHBoxLayout(self)
        layout.setContentsMargins(2, 0, 2, 0)
        # Shown only after a "wrong instrument" result, next to "Connect anyway…".
        self.retry_button = QtWidgets.QPushButton("Retry", self)
        self.retry_button.setToolTip("Connect again at the same address, with the identity check")
        self.retry_button.setVisible(False)
        self.connect_button = QtWidgets.QPushButton("Connect", self)
        self.panel_button = QtWidgets.QPushButton("Panel", self)
        self.scan_button = QtWidgets.QPushButton("Scan settings…", self)
        self.scan_button.setToolTip(SCAN_SETTINGS_TOOLTIP)
        self.remove_button = QtWidgets.QPushButton("Remove", self)
        for button in (
            self.retry_button, self.connect_button, self.panel_button, self.scan_button, self.remove_button
        ):
            layout.addWidget(button)
        # Wide enough for every label the first button takes.
        metrics = self.connect_button.fontMetrics()
        self.connect_button.setMinimumWidth(metrics.horizontalAdvance("Connect anyway…") + 24)


class DeviceManagerWindow(QtWidgets.QMainWindow):
    """See the module docstring. Signals: ``entered`` after Enter ZMeter
    (list saved and frozen), ``quit_requested`` after Quit."""

    entered = QtCore.pyqtSignal()
    quit_requested = QtCore.pyqtSignal()
    _search_finished = QtCore.pyqtSignal(object)

    def __init__(
        self,
        session: Session,
        *,
        drivers: Sequence[DriverInfo],
        working_path: str | Path,
        addable_drivers: Sequence[str] | None = None,
        known: Mapping[str, Sequence[KnownAddress]] | None = None,
        search: Callable[[], SearchResult] | None = None,
        open_panel: Callable[[str], None] | None = None,
        import_workbook: Callable[[Path], object] | None = None,
        channel_info: Callable[[str], DeviceChannels] | None = None,
        connect_running: Callable[[str], bool] | None = None,
        parent=None,
    ):
        super().__init__(parent)
        self.session = session
        self.drivers = {info.driver_id: info for info in drivers}
        # Drivers offered by Add (available ones); every driver still loads.
        self.addable_drivers = tuple(addable_drivers) if addable_drivers is not None else tuple(self.drivers)
        self.working_path = Path(working_path)
        self.known = {driver: tuple(items) for driver, items in (known or {}).items()}
        self._search = search
        self._open_panel = open_panel
        self._import_workbook = import_workbook
        self._channel_info = channel_info
        # True while a device's own connect is running, however it was started
        # (a connect started in the device's panel has no Session status).
        self._connect_running = connect_running
        self.found: tuple[FoundAddress, ...] | None = None
        self.last_search_at: float | None = None
        self._search_thread: threading.Thread | None = None
        self._entered = False
        self._quitting = False
        self._updating = False
        self._rows: dict[str, int] = {}
        # The selected row and its device; kept here because every change of
        # the list builds the table anew.
        self._selected: tuple[int, str] | None = None
        # Set when the operator dragged a column: the widths stay from then on.
        self._columns_dragged = False
        self._laying_out = False

        self.setWindowTitle("ZMeter Device Manager")
        screen = self.screen()
        if screen is not None:
            self.setGeometry(default_window_rect(screen.availableGeometry()))
        self._build_ui()
        self._search_finished.connect(self._apply_search, QtCore.Qt.ConnectionType.QueuedConnection)
        self._bridge = QtEventBridge(session.bus, parent=self)
        self._bridge.event.connect(self._on_event)
        self.refresh_table()

    # --- layout -------------------------------------------------------------

    def _build_ui(self) -> None:
        central = QtWidgets.QWidget(self)
        layout = QtWidgets.QVBoxLayout(central)
        bar = QtWidgets.QHBoxLayout()
        self.add_button = QtWidgets.QPushButton("Add device…", central)
        self.search_button = QtWidgets.QPushButton("Search", central)
        self.search_button.setToolTip(SEARCH_TOOLTIP)
        self.connect_all_button = QtWidgets.QPushButton("Connect all", central)
        self.disconnect_all_button = QtWidgets.QPushButton("Disconnect all", central)
        self.move_up_button = QtWidgets.QPushButton("Move up", central)
        self.move_down_button = QtWidgets.QPushButton("Move down", central)
        self.load_button = QtWidgets.QPushButton("Load…", central)
        self.save_as_button = QtWidgets.QPushButton("Save as…", central)
        self.save_as_button.setToolTip(
            "Write a copy. The device list itself is saved automatically on Enter ZMeter and on Quit."
        )
        self.enter_button = QtWidgets.QPushButton("Enter ZMeter", central)
        self.enter_button.setDefault(True)
        self.quit_button = QtWidgets.QPushButton("Quit", central)
        for button in (
            self.add_button, self.search_button, self.connect_all_button, self.disconnect_all_button,
            self.move_up_button, self.move_down_button, self.load_button, self.save_as_button,
        ):
            bar.addWidget(button)
        bar.addStretch(1)
        bar.addWidget(self.enter_button)
        bar.addWidget(self.quit_button)
        layout.addLayout(bar)

        info = QtWidgets.QHBoxLayout()
        self.file_label = QtWidgets.QLabel(central)
        self.search_label = QtWidgets.QLabel("Last search: never", central)
        info.addWidget(self.file_label, 1)
        info.addWidget(self.search_label)
        layout.addLayout(info)

        self.table = _DeviceTable(0, len(COLUMNS), central)
        self.table.setHorizontalHeaderLabels(COLUMNS)
        self.table.verticalHeader().setVisible(False)
        self.table.setSelectionBehavior(QtWidgets.QAbstractItemView.SelectionBehavior.SelectRows)
        self.table.setSelectionMode(QtWidgets.QAbstractItemView.SelectionMode.SingleSelection)
        self.table.setEditTriggers(QtWidgets.QAbstractItemView.EditTrigger.NoEditTriggers)
        self.table.itemSelectionChanged.connect(self._on_selection_changed)
        self.table.resized.connect(self._share_column_widths)
        self.table.horizontalHeader().sectionResized.connect(self._on_column_resized)
        layout.addWidget(self.table, 3)
        self.name_problem_label = QtWidgets.QLabel(central)
        self.name_problem_label.setStyleSheet("color: #b00020;")
        self.name_problem_label.setVisible(False)
        layout.addWidget(self.name_problem_label)

        self.log = QtWidgets.QPlainTextEdit(central)
        configure_device_log(self.log, visible_lines=6)
        layout.addWidget(self.log, 1)
        self.setCentralWidget(central)

        self.add_button.clicked.connect(self.add_device)
        self.search_button.clicked.connect(self.start_search)
        self.connect_all_button.clicked.connect(self.connect_all)
        self.disconnect_all_button.clicked.connect(self.disconnect_all)
        self.move_up_button.clicked.connect(lambda: self.move_selected(-1))
        self.move_down_button.clicked.connect(lambda: self.move_selected(1))
        self.load_button.clicked.connect(self.load)
        self.save_as_button.clicked.connect(self.save_as)
        self.enter_button.clicked.connect(self.enter)
        self.quit_button.clicked.connect(self.request_quit)
        self.search_button.setEnabled(self._search is not None)

    # --- prompts (tests replace these) ----------------------------------------

    def ask(self, title: str, text: str, choices: Sequence[tuple[str, str]], default: str) -> str:
        """Ask one question; ``choices`` are ``(key, button text)``."""
        box = QtWidgets.QMessageBox(self)
        box.setWindowTitle(title)
        box.setText(text)
        buttons = {}
        for key, label in choices:
            role = QtWidgets.QMessageBox.ButtonRole.RejectRole if key == CANCEL else QtWidgets.QMessageBox.ButtonRole.AcceptRole
            buttons[box.addButton(label, role)] = key
            if key == default:
                box.setDefaultButton(list(buttons)[-1])
        box.exec()
        return buttons.get(box.clickedButton(), CANCEL)

    def choose_open_file(self, title: str, file_filter: str) -> str:
        path, _ = QtWidgets.QFileDialog.getOpenFileName(self, title, str(self.working_path.parent), file_filter)
        return path

    def choose_save_file(self, title: str, file_filter: str) -> str:
        path, _ = QtWidgets.QFileDialog.getSaveFileName(self, title, str(self.working_path.parent), file_filter)
        return path

    def choose_folder(self, title: str) -> str:
        return QtWidgets.QFileDialog.getExistingDirectory(self, title, str(self.working_path.parent.parent))

    def run_dialog(self, dialog: QtWidgets.QDialog) -> bool:
        return dialog.exec() == QtWidgets.QDialog.DialogCode.Accepted

    # --- log ------------------------------------------------------------------

    def log_message(self, level: str, message: str) -> None:
        append_device_log(self.log, str(level).upper(), message)

    def log_lines(self) -> list[str]:
        return self.log.toPlainText().splitlines()

    # --- table ----------------------------------------------------------------

    def refresh_table(self) -> None:
        """Rebuild every row from the Session."""
        self._updating = True
        try:
            devices = self.session.devices()
            self.table.setRowCount(0)
            self._rows = {}
            for row, device in enumerate(devices):
                self.table.insertRow(row)
                # A name maps to the row the Session resolves it to (the valid
                # entry); a bad entry that repeats a name keeps its own row.
                if device.name not in self._rows or (
                    devices[self._rows[device.name]].entry.problem and not device.entry.problem
                ):
                    self._rows[device.name] = row
                for column in (DRIVER_COLUMN, IDENTITY_COLUMN, STATUS_COLUMN):
                    self.table.setItem(row, column, QtWidgets.QTableWidgetItem())
                name_box = NameBox(lambda text, name=device.name: self.new_name_problem(name, text), self.table)
                name_box.committed.connect(lambda text, name=device.name: self._apply_name(name, text))
                name_box.problem_changed.connect(self._show_typed_name_problem)
                self.table.setCellWidget(row, NAME_COLUMN, name_box)
                box = AddressBox(self.table)
                box.committed.connect(lambda text, name=device.name: self.set_address(name, text))
                self.table.setCellWidget(row, ADDRESS_COLUMN, box)
                actions = _RowActions(self.table)
                actions.retry_button.clicked.connect(lambda _=False, name=device.name: self.retry_connection(name))
                actions.connect_button.clicked.connect(lambda _=False, name=device.name: self.toggle_connection(name))
                actions.panel_button.clicked.connect(lambda _=False, name=device.name: self.open_panel(name))
                actions.scan_button.clicked.connect(lambda _=False, name=device.name: self.open_scan_settings(name))
                actions.remove_button.clicked.connect(
                    lambda _=False, name=device.name, index=row: self.remove_device(name, index=index)
                )
                self.table.setCellWidget(row, ACTIONS_COLUMN, actions)
                buttons = actions.findChildren(QtWidgets.QPushButton)
                _RowPicker(self.table, row, (name_box, box, box.lineEdit(), actions, *buttons), actions)
            for row, device in enumerate(devices):
                self._show_device(device, row)
            self._lay_out_columns()
            self._restore_selection([device.name for device in devices])
        finally:
            self._updating = False
        self.show_name_problem("")
        self._refresh_controls()

    def _lay_out_columns(self) -> None:
        self._laying_out = True
        try:
            for column in (STATUS_COLUMN, ACTIONS_COLUMN):
                self.table.resizeColumnToContents(column)
            header = self.table.horizontalHeader()
            header.setSectionResizeMode(ADDRESS_COLUMN, QtWidgets.QHeaderView.ResizeMode.Stretch)
            header.setMinimumSectionSize(min(COLUMN_MINIMUMS.values()))
            self.table.resizeRowsToContents()
        finally:
            self._laying_out = False
        self._share_column_widths()

    def _share_column_widths(self) -> None:
        """Name, Driver and Identity get their share of the width that Status
        and Actions leave; Address stretches over the rest."""
        if self._columns_dragged or self._laying_out:
            return
        self._laying_out = True
        try:
            spare = self.table.viewport().width() - sum(
                self.table.columnWidth(column) for column in (STATUS_COLUMN, ACTIONS_COLUMN)
            )
            whole = sum(COLUMN_SHARES.values())
            for column in (NAME_COLUMN, DRIVER_COLUMN, IDENTITY_COLUMN):
                width = int(spare * COLUMN_SHARES[column] / whole)
                self.table.setColumnWidth(column, max(width, COLUMN_MINIMUMS[column]))
        finally:
            self._laying_out = False

    def _on_column_resized(self, column: int, _old: int, _new: int) -> None:
        # Address also changes by itself when the window or a neighbour does.
        if not (self._laying_out or self._updating) and column in (NAME_COLUMN, DRIVER_COLUMN, IDENTITY_COLUMN):
            self._columns_dragged = True

    # --- selection and order ----------------------------------------------------

    def _on_selection_changed(self) -> None:
        if self._updating:
            return
        rows = self.table.selectionModel().selectedRows()
        row = rows[0].row() if rows else -1
        devices = self.session.devices()
        self._selected = (row, devices[row].name) if 0 <= row < len(devices) else None
        self._refresh_move_buttons()

    def _restore_selection(self, names: Sequence[str]) -> None:
        """Select the same device again after the table was built anew."""
        if self._selected is None:
            return
        row, name = self._selected
        if not (row < len(names) and names[row] == name):
            row = self._rows.get(name, -1)
        if row < 0:
            self._selected = None
            return
        self._selected = (row, name)
        self.table.show_selected(row)

    def move_selected(self, steps: int) -> bool:
        """Move the selected device ``steps`` rows down (up when negative).
        It stays selected, so the button can be clicked again."""
        if self._selected is None:
            return False
        row, name = self._selected
        new = self._run(f"{name} was not moved", lambda: self.session.move(name, steps, index=row))
        if new is None or new == row:
            return False
        self._selected = (new, name)
        self.refresh_table()
        self.table.scrollTo(self.table.model().index(new, STATUS_COLUMN))
        return True

    def _refresh_move_buttons(self) -> None:
        frozen = self.session.frozen
        last = len(self.session.names) - 1
        row = None if self._selected is None else self._selected[0]
        for button, where, at_end in (
            (self.move_up_button, "up", row == 0),
            (self.move_down_button, "down", row == last),
        ):
            button.setVisible(not frozen)
            button.setEnabled(row is not None and not at_end)
            if row is None:
                button.setToolTip(MOVE_NO_SELECTION)
            elif at_end:
                button.setToolTip(f"{self._selected[1]} is the {'first' if where == 'up' else 'last'} device.")
            else:
                button.setToolTip(MOVE_TIP.format(where=where))

    def name_problem(self, device: SessionDevice) -> str:
        """Why the row's name is marked red: not a valid name, or a bad
        entry that repeats another row's name. Empty when the name is fine."""
        problem = loaded_name_problem(device.name)
        if problem:
            return problem
        if device.entry.problem:
            same = sum(1 for other in self.session.devices() if other.name == device.name)
            if same > 1:
                return f"the name {device.name!r} is used by another device"
        return ""

    def new_name_problem(self, name: str, new_name: str) -> str:
        """Why device ``name`` cannot be called ``new_name``, or ""."""
        return new_name_problem(new_name, [other for other in self.session.names if other != name])

    def _show_typed_name_problem(self, problem: str) -> None:
        self.show_name_problem(f"Name: {problem}" if problem else "")

    def _apply_name(self, name: str, new_name: str) -> None:
        if not self.rename(name, new_name):
            box = self.table.cellWidget(self._rows[name], NAME_COLUMN) if name in self._rows else None
            if box is not None:
                box.restore()

    def show_name_problem(self, text: str) -> None:
        self.name_problem_label.setText(text)
        self.name_problem_label.setVisible(bool(text))

    def _show_device(self, device: SessionDevice, row: int | None = None) -> None:
        if row is None:
            row = self._rows.get(device.name)
        if row is None or row >= self.table.rowCount():
            return
        frozen = self.session.frozen
        idle = device.status not in LIVE_STATUSES
        valid = not device.entry.problem
        self._updating = True
        try:
            editable = valid and idle and not frozen
            name_problem = self.name_problem(device)
            if name_problem:
                tip = f"{name_problem}. Remove this row, or fix the name in the file and load it again."
            elif editable:
                tip = RENAME_TIP
            elif frozen:
                tip = LIST_FIXED
            elif valid:
                tip = "Disconnect the device to rename it"
            else:
                tip = self._not_built_reason(device)
            name_box: NameBox = self.table.cellWidget(row, NAME_COLUMN)
            name_box.set_state(device.name, editable=editable, problem=name_problem, tip=tip)
            info = self.drivers.get(device.driver)
            driver_item = self.table.item(row, DRIVER_COLUMN)
            driver_item.setText(device.driver or "?")
            driver_item.setToolTip(info.address_hint if info else "")
            identity_item = self.table.item(row, IDENTITY_COLUMN)
            identity_item.setText(device.identity)
            identity_item.setToolTip(device.identity)  # the column is narrow
            status_item = self.table.item(row, STATUS_COLUMN)
            status_item.setText(_status_text(device.status.value))
            status_item.setToolTip(device.reason)
            style_status(status_item, device.status.value)
            box: AddressBox = self.table.cellWidget(row, ADDRESS_COLUMN)
            box.set_state(device.address, self._choices_for(device))
            box.setEnabled(valid and idle and not frozen)
            if frozen:
                box.setToolTip(ADDRESS_FIXED)
            elif not valid:
                box.setToolTip(self._not_built_reason(device))
            elif not idle:
                box.setToolTip("Disconnect the device to change its address")
            else:
                box.setToolTip("")
            actions: _RowActions = self.table.cellWidget(row, ACTIONS_COLUMN)
            built = device.status is not DeviceStatus.BUILD_FAILED
            # Why Connect, Panel and Scan settings are greyed out ("" when built).
            not_built = "" if built else self._not_built_reason(device)
            wrong = device.status is DeviceStatus.WRONG_INSTRUMENT
            if device.status in LIVE_STATUSES:
                actions.connect_button.setText("Disconnect")
            elif wrong:
                actions.connect_button.setText("Connect anyway…")
            else:
                actions.connect_button.setText("Connect")
            actions.connect_button.setEnabled(built)
            actions.connect_button.setToolTip(
                "Connect once without the identity check (asks first)" if wrong else not_built
            )
            if actions.retry_button.isHidden() == wrong:
                # The plain Retry appears only next to "Connect anyway…".
                actions.retry_button.setVisible(wrong)
                self.table.resizeColumnToContents(ACTIONS_COLUMN)
            actions.panel_button.setEnabled(built and self._open_panel is not None)
            actions.panel_button.setToolTip(
                not_built or ("" if self._open_panel is not None else "Panels are not available in this start.")
            )
            actions.scan_button.setEnabled(built and self._channel_info is not None)
            actions.scan_button.setToolTip(
                not_built
                or (SCAN_SETTINGS_TOOLTIP if self._channel_info is not None
                    else "Scan settings are not available in this start.")
            )
            actions.remove_button.setEnabled(not frozen)
            actions.remove_button.setToolTip(LIST_FIXED if frozen else "")
            self.table.resizeColumnToContents(STATUS_COLUMN)
        finally:
            self._updating = False

    @staticmethod
    def _not_built_reason(device: SessionDevice) -> str:
        """Why a "Build failed" row's controls are greyed out."""
        if device.entry.problem:
            return _sentence(f"This row cannot be used: {device.entry.problem}") + (
                " Remove it, or fix the file and load it again."
            )
        return _sentence(f"Not available: {device.name} could not be built ({device.reason})")

    def _refresh_controls(self) -> None:
        frozen = self.session.frozen
        self._refresh_move_buttons()
        self.load_button.setEnabled(not frozen)
        self.load_button.setToolTip(LIST_FIXED if frozen else "")
        searching = self._search_thread is not None
        self.search_button.setEnabled(self._search is not None and not searching)
        self.search_button.setText("Searching…" if searching else "Search")
        if self._search is None:
            self.search_button.setToolTip("Search is not available in this start.")
        elif searching:
            self.search_button.setToolTip("A search is running. Wait until it ends.")
        else:
            self.search_button.setToolTip(SEARCH_TOOLTIP)
        # Enter ZMeter waits for every connect that is still running; the
        # status events re-enable it when the last one ends.
        connecting = self.connecting_names()
        self.enter_button.setEnabled(not connecting)
        self.enter_button.setToolTip(
            f"Waiting for {_names_text(connecting)} to finish connecting." if connecting else ""
        )
        dirty = ""
        if self.session.dirty:
            dirty = " (unsaved changes)" if self._entered else " (unsaved changes; saved on Enter ZMeter or Quit)"
        self.file_label.setText(f"Working file: {self.working_path}{dirty}")

    def _choices_for(self, device: SessionDevice):
        info = self.drivers.get(device.driver)
        if info is None:
            return ()
        used_by = {
            str(other.address): other.name
            for other in self.session.devices()
            if other.name != device.name and other.address not in ("", None)
        }
        return address_choices(info, self.known.get(info.driver_id, ()), self.found, used_by)

    def _other_addresses(self, name: str):
        return [d.address for d in self.session.devices() if d.name != name and d.address not in ("", None)]

    def address_helper(self, info: DriverInfo):
        """``(choices, default)`` for a device of ``info`` that is not in the
        list yet (the Add dialog)."""
        used_by = {str(d.address): d.name for d in self.session.devices() if d.address not in ("", None)}
        known = self.known.get(info.driver_id, ())
        choices = address_choices(info, known, self.found, used_by)
        return choices, default_address(info, known, self.found, used_by.keys())

    # --- events ---------------------------------------------------------------

    def _on_event(self, event) -> None:
        if isinstance(event, DeviceListChanged):
            self.refresh_table()
        elif isinstance(event, DeviceStatusChanged):
            try:
                device = self.session.device(event.device)
            except SessionError:
                return
            self._show_device(device)
            self._log_status(event)
            self._refresh_controls()
        elif isinstance(event, ScanSettingsChanged):
            self._refresh_controls()
        elif isinstance(event, SessionFrozen):
            self.refresh_table()
        elif isinstance(event, StateChanged):
            # A device's own state changed, for example a connect started in
            # its panel began or ended: Enter ZMeter follows it.
            self._refresh_controls()
        elif isinstance(event, LogEntry):
            self.log_message(event.level, f"{event.device}: {event.message}")

    def _log_status(self, event: DeviceStatusChanged) -> None:
        # A declarative device's Runner logs its own connect and identity
        # check; these lines cover the Session's view.
        status = event.status
        if status == DeviceStatus.CONNECTED_NOT_VERIFIED.value:
            self.log_message("INFO", f"{event.device} connected (not verified: this driver does not identify the instrument yet)")
        elif status == DeviceStatus.WRONG_INSTRUMENT.value:
            reason = event.reason if event.reason.startswith("wrong instrument") else f"wrong instrument? {event.reason}"
            self.log_message(
                "WARNING",
                _sentence(f"{event.device}: {reason}")
                + " Check the cable and the address, then click Retry; or use Connect anyway.",
            )
        elif status == DeviceStatus.FAILED.value:
            if event.reason.startswith(DISCONNECT_FAILED):
                reason = event.reason[len(DISCONNECT_FAILED):].strip()
                self.log_message(
                    "ERROR",
                    _sentence(f"{event.device} was not disconnected: {reason}")
                    + " It may still be connected; try Disconnect again or use its panel.",
                )
            else:
                self.log_message(
                    "ERROR",
                    _sentence(f"{event.device} did not connect: {event.reason}")
                    + " Check the address and that the instrument is on, then click Connect again.",
                )
        elif status == DeviceStatus.BUILD_FAILED.value and event.reason:
            self.log_message("ERROR", _sentence(f"{event.device} could not be built: {event.reason}"))

    # --- list operations --------------------------------------------------------

    def _run(self, refused: str, operation: Callable[[], object]):
        """Run one Session operation. ``refused`` says what did not happen
        ("sr860_0 was not renamed"); with the reason it is the one sentence
        the operator reads in the log pane when the operation is refused."""
        try:
            return operation()
        except SessionError as exc:
            self.log_message("WARNING", _sentence(f"{refused}: {exc}"))
        except Exception as exc:  # noqa: BLE001 - shown, never raised into Qt
            reason = str(exc).strip()
            self.log_message("ERROR", _sentence(f"{refused}: {reason}" if reason else refused))
        finally:
            self._refresh_controls()
        return None

    def add_device(self) -> None:
        busy = self.session.busy()
        if busy:
            self.log_message("WARNING", f"No device can be added while ZMeter is busy ({', '.join(busy)}).")
            return
        drivers = sorted(
            (self.drivers[d] for d in self.addable_drivers if d in self.drivers), key=lambda info: info.driver_id
        )
        dialog = AddDeviceDialog(drivers, self.session.names, self.address_helper, parent=self)
        if not self.run_dialog(dialog):
            return
        self.add(dialog.driver, dialog.name, dialog.address)

    def add(self, driver: str, name: str | None = None, address: str | None = None):
        """Add a device; ``address`` None means the default address."""
        if address is None:
            info = self.drivers.get(driver)
            address = "" if info is None else self.address_helper(info)[1]
        device = self._run(f"{name or driver} was not added", lambda: self.session.add(driver, name=name, address=address))
        if device is not None:
            where = f" at {device.address}" if device.address else ""
            self.log_message("INFO", f"Added {device.name} ({device.driver}){where}")
            self._save_after_enter()
        return device

    def remove_device(self, name: str, index: int | None = None) -> None:
        """Remove ``name``; ``index`` is its row, so a bad entry that repeats
        a valid entry's name is removed, not the valid device."""
        if self.session.frozen:
            return
        before = len(self.session.names)
        self._run(f"{name} was not removed", lambda: self.session.remove(name, index=index))
        if len(self.session.names) < before:
            self.log_message("INFO", f"Removed {name}")

    def rename(self, name: str, new_name: str) -> bool:
        new_name = new_name.strip()
        if new_name == name:
            return True
        device = self._run(f"{name} was not renamed", lambda: self.session.rename(name, new_name))
        if device is None:
            return False
        self.log_message("WARNING", f"Renamed {name} to {new_name}. {RENAME_WARNING}")
        return True

    def set_address(self, name: str, address: str) -> None:
        device = self._run(f"The address of {name} was not changed", lambda: self.session.set_address(name, address))
        if device is None:
            try:
                self._show_device(self.session.device(name))
            except SessionError:
                pass
            return
        self.log_message("INFO", f"{name}: address set to {address or '(empty)'}")
        self._refresh_all_choices()

    def _refresh_all_choices(self) -> None:
        for row, device in enumerate(self.session.devices()):
            self._show_device(device, row)

    # --- connections ----------------------------------------------------------

    def toggle_connection(self, name: str) -> None:
        try:
            device = self.session.device(name)
        except SessionError:
            return
        if device.status in LIVE_STATUSES:
            self._run(f"{name} was not disconnected", lambda: self.session.disconnect(name))
        elif device.status is DeviceStatus.WRONG_INSTRUMENT:
            self.connect_anyway(name)
        else:
            self._run(f"{name} was not connected", lambda: self.session.connect(name))

    def retry_connection(self, name: str) -> None:
        """Retry after "wrong instrument": the normal checked connect at the
        same address (for example after fixing a cable)."""
        self._run(f"{name} was not connected", lambda: self.session.connect(name))

    def connect_anyway(self, name: str) -> None:
        device = self.session.device(name)
        answer = self.ask(
            "Connect anyway",
            f"{name} at {device.address} did not identify as expected:\n{device.reason}\n\n"
            "Connect once without the identity check? This is written to the log.",
            ((YES, "Connect anyway"), (CANCEL, "Cancel")),
            CANCEL,
        )
        if answer == YES:
            self._run(f"{name} was not connected", lambda: self.session.connect(name, accept_identity=True))

    def connect_all(self) -> None:
        started = self._run("Connect all did not run", self.session.connect_all)
        if started is None:
            return
        if started:
            message = f"Connect all: connecting {_names_text(started)}."
        else:
            message = "Connect all: no device is waiting to be connected."
        # Rows that Connect all leaves alone are named, not skipped silently.
        devices = self.session.devices()
        wrong = [d.name for d in devices if d.status is DeviceStatus.WRONG_INSTRUMENT]
        unbuilt = [d.name for d in devices if d.status is DeviceStatus.BUILD_FAILED]
        if wrong:
            message += f" Left alone (wrong instrument; use Retry or Connect anyway in the row): {_names_text(wrong)}."
        if unbuilt:
            message += f" Left alone (build failed): {_names_text(unbuilt)}."
        self.log_message("INFO", message)

    def disconnect_all(self) -> None:
        started = self._run("Disconnect all did not run", self.session.disconnect_all)
        if started is None:
            return
        if started:
            self.log_message("INFO", f"Disconnect all: disconnecting {_names_text(started)}.")
        else:
            self.log_message("INFO", "Disconnect all: no device is connected.")

    def open_panel(self, name: str) -> None:
        if self._open_panel is None:
            return
        self._run(f"The panel of {name} was not opened", lambda: self._open_panel(name))

    def scan_settings_dialog(self, name: str) -> ScanSettingsDialog | None:
        """The scan settings popup of one built device (None if it has no
        channel information)."""
        if self._channel_info is None:
            return None
        device = self.session.device(name)
        try:
            channels = self._channel_info(name)
        except Exception as exc:  # noqa: BLE001 - shown in the popup
            channels = DeviceChannels(problem=f"could not read the channels: {type(exc).__name__}: {exc}")
        return ScanSettingsDialog(
            name,
            channels,
            scan_ranges=device.entry.scan_ranges,
            scan_channels=device.entry.scan_channels,
            busy=self.session.busy(),
            parent=self,
        )

    def open_scan_settings(self, name: str) -> bool:
        """Open the popup; on OK store its values on the Session (the device
        is not rebuilt). True when something was stored."""
        try:
            dialog = self.scan_settings_dialog(name)
        except SessionError:
            return False
        if dialog is None or not self.run_dialog(dialog) or not dialog.editable:
            return False
        return self.apply_scan_settings(name, dialog)

    def apply_scan_settings(self, name: str, dialog: ScanSettingsDialog) -> bool:
        before = self.session.device(name).entry
        device = self._run(
            f"The scan settings of {name} were not changed",
            lambda: self.session.set_scan_settings(
                name, scan_ranges=dialog.scan_ranges(), scan_channels=dialog.scan_channels()
            ),
        )
        if device is None or device.entry == before:
            return False
        self.log_message("INFO", f"{name}: scan settings changed")
        self._save_after_enter()
        return True

    # --- search ---------------------------------------------------------------

    def start_search(self) -> bool:
        """Run Search off the GUI thread. False when it cannot start."""
        if self._search is None or self._search_thread is not None:
            return False
        busy = self.session.busy()
        if busy:
            self.log_message("WARNING", f"No search while ZMeter is busy ({', '.join(busy)}).")
            return False
        search = self._search
        signal = self._search_finished

        def run():
            try:
                result = search()
            except Exception as exc:  # noqa: BLE001 - the search never raises; be safe
                result = SearchResult((), (("error", f"Search failed: {type(exc).__name__}: {exc}"),), time.time())
            try:
                signal.emit(result)
            except RuntimeError:
                pass  # the window was deleted meanwhile

        self._search_thread = threading.Thread(target=run, name="zmeter-device-search", daemon=True)
        self.log_message("INFO", "Search: listing VISA resources, COM ports, Kinesis and NI devices (nothing is sent)")
        self._refresh_controls()
        self._search_thread.start()
        return True

    @property
    def searching(self) -> bool:
        return self._search_thread is not None

    def _apply_search(self, result: SearchResult) -> None:
        self._search_thread = None
        self.found = tuple(result.found)
        self.last_search_at = result.finished_at or time.time()
        stamp = time.strftime("%H:%M:%S", time.localtime(self.last_search_at))
        self.search_label.setText(f"Last search: {stamp}, {len(self.found)} found")
        for level, text in result.lines:
            self.log_message(level, f"Search: {text}")
        self.fill_default_addresses()
        self._refresh_all_choices()
        self._refresh_controls()

    def fill_default_addresses(self) -> None:
        """Fill the default address into every row whose address is empty
        (ADR 005, decision 4). A filled-in address is never replaced."""
        if self.session.frozen:
            return
        for device in self.session.devices():
            info = self.drivers.get(device.driver)
            if (
                info is None
                or device.entry.problem
                or device.address not in ("", None)
                or device.status in LIVE_STATUSES
            ):
                continue
            address = default_address(
                info, self.known.get(info.driver_id, ()), self.found, self._other_addresses(device.name)
            )
            if not address:
                continue
            if self._run(f"The address of {device.name} was not filled in", lambda d=device, a=address: self.session.set_address(d.name, a)):
                self.log_message("INFO", f"{device.name}: address {address} filled in (default)")

    # --- files ----------------------------------------------------------------

    def save(self) -> bool:
        try:
            self.session.save(self.working_path)
        except Exception as exc:  # noqa: BLE001 - shown to the operator
            self.log_message("ERROR", f"Could not save {self.working_path}: {exc}")
            self._refresh_controls()
            return False
        self.log_message("INFO", f"Saved {len(self.session.names)} device(s) to {self.working_path}")
        self._refresh_controls()
        return True

    def _save_after_enter(self) -> None:
        """No Enter ZMeter or Quit follows any more that would save."""
        if self._entered and not self.save():
            self.log_message(
                "WARNING",
                "The change is in use, but it will be missing at the next start unless a later save "
                "succeeds. The next change saves again.",
            )

    def save_as(self) -> bool:
        path = self.choose_save_file("Save the device list as", "Device config (*.json)")
        if not path:
            return False
        path = Path(path)
        if path.suffix.casefold() != ".json":
            path = path.with_suffix(".json")
        try:
            save_device_config(self.session.config(), path)
        except Exception as exc:  # noqa: BLE001
            self.log_message("ERROR", f"Could not save {path}: {exc}")
            return False
        self.log_message("INFO", f"Saved a copy to {path}; the working file stays {self.working_path}")
        return True

    def _confirm_discard(self, action: str) -> bool:
        """Save / Discard / Cancel when the list has unsaved changes. True
        when the caller may go on."""
        if not self.session.dirty:
            return True
        answer = self.ask(
            "Unsaved changes",
            f"The device list has unsaved changes. Save them to {self.working_path} before you {action}?",
            ((SAVE, "Save"), (DISCARD, "Discard"), (CANCEL, "Cancel")),
            SAVE,
        )
        if answer == SAVE:
            return self.save()
        return answer == DISCARD

    def load(self) -> bool:
        """Load... a device config (JSON) or a workbook (the import list)."""
        if self.session.frozen or not self._confirm_discard("load another list"):
            return False
        path = self.choose_open_file(
            "Load a device list", "Device config (*.json);;Excel workbook (*.xlsx);;All files (*)"
        )
        if not path:
            return False
        return self.load_path(Path(path))

    def load_path(self, path: Path) -> bool:
        path = Path(path)
        if path.suffix.casefold() == ".xlsx":
            return self.import_from(path)
        try:
            config = load_device_config(path, self.drivers.values())
        except (OSError, DeviceConfigFileError) as exc:
            # A file error reads "[Errno 2] No such file…"; show its plain part.
            reason = f"{path}: {exc.strerror}" if isinstance(exc, OSError) and exc.strerror else str(exc)
            self.log_message("ERROR", _sentence(f"Nothing was loaded and the current list is kept: {reason}"))
            return False
        dirty = path.resolve() != self.working_path.resolve()
        self._replace(config, dirty=dirty, source=str(path))
        return True

    def import_from(self, path: Path) -> bool:
        """Read a workbook and show the import list (ADR 005, decision 5)."""
        if self._import_workbook is None:
            self.log_message("ERROR", "Nothing was imported: Excel import is not available in this start.")
            return False
        try:
            result = self._import_workbook(Path(path))
        except Exception as exc:  # noqa: BLE001 - the loader's errors are shown
            self.log_message(
                "ERROR",
                _sentence(f"Nothing was imported and the current list is kept; {path} could not be read: {exc}"),
            )
            return False
        dialog = ImportDialog(result, str(path), parent=self)
        if not self.run_dialog(dialog):
            return False
        self._replace(dialog.config(), dirty=True, source=f"{path} (import)")
        return True

    def load_previous_folder(self) -> bool:
        """Load from a previous ZMeter folder: its config/device_config.json,
        else its device_config.xlsx. Reads only (phase 2 decision 3)."""
        folder = self.choose_folder("Choose a previous ZMeter folder")
        if not folder:
            return False
        folder = Path(folder)
        for candidate in (folder / "config" / "device_config.json", folder / "device_config.xlsx"):
            if candidate.is_file():
                return self.load_path(candidate)
        self.log_message(
            "WARNING",
            f"Nothing was loaded: {folder} has neither config/device_config.json nor device_config.xlsx.",
        )
        return False

    def _replace(self, config, *, dirty: bool, source: str) -> None:
        self.session.replace(config, dirty=dirty)
        problems = config.problems
        self.log_message(
            "INFO",
            f"Loaded {len(config.devices)} device(s) from {source}"
            + (f"; {len(problems)} bad entr{'y' if len(problems) == 1 else 'ies'}" if problems else ""),
        )
        for _index, name, reason in problems:
            self.log_message("ERROR", f"{name or '(no name)'}: {reason}")
        self._refresh_controls()

    def offer_first_start(self, workbook: Path | None) -> str:
        """No working file yet: import the workbook, load from a previous
        ZMeter folder, or start with an empty list. Returns the choice."""
        choices = []
        if workbook is not None and workbook.is_file() and self._import_workbook is not None:
            choices.append((IMPORT, "Import device_config.xlsx"))
        choices.append((PREVIOUS, "Load from a previous ZMeter folder…"))
        choices.append((EMPTY, "Start with an empty list"))
        answer = self.ask(
            "First start",
            f"There is no device list at {self.working_path} yet.",
            choices,
            choices[0][0],
        )
        if answer == IMPORT:
            if not self.import_from(workbook):
                return EMPTY
        elif answer == PREVIOUS:
            if not self.load_previous_folder():
                return EMPTY
        else:
            answer = EMPTY
        return answer

    # --- Enter and Quit ---------------------------------------------------------

    @property
    def has_entered(self) -> bool:
        return self._entered

    def enter(self) -> bool:
        """Save, fix the list and hand over to the main window. Connects
        nothing; unconnected devices are listed by the main window. Refused
        while a device is still connecting (every way of entering ends
        here, so the check holds for the button and for the Enter key)."""
        if self._entered:
            return False
        connecting = self.connecting_names()
        if connecting:
            self.log_message(
                "WARNING",
                f"Enter ZMeter is not possible yet: waiting for {_names_text(connecting)} to finish connecting. "
                "Wait, or click Disconnect in that row if it shows one.",
            )
            self._refresh_controls()
            return False
        try:
            self.session.save(self.working_path)
        except Exception as exc:  # noqa: BLE001
            self.log_message("ERROR", f"Could not save {self.working_path}: {exc}")
            answer = self.ask(
                "Could not save",
                f"The device list could not be saved to {self.working_path}:\n{exc}\n\nEnter ZMeter without saving?",
                ((YES, "Enter without saving"), (CANCEL, "Cancel")),
                CANCEL,
            )
            if answer != YES:
                return False
        self.session.freeze()
        self._entered = True
        self.enter_button.hide()
        self.quit_button.hide()
        self.save_as_button.setToolTip("Write a copy. The device list itself is saved after every change.")
        self.entered.emit()
        self.close()
        return True

    def end_session(self) -> None:
        """The program ends: follow no events any more."""
        self._quitting = True  # nothing to ask or save
        self._bridge.close()
        self.close()

    def request_quit(self) -> bool:
        """Save the list and quit ZMeter from the Device Manager. When the
        save fails it asks whether to quit anyway. False when cancelled."""
        if self._entered or self._quitting:
            return True
        if self.session.dirty and not self.save():
            answer = self.ask(
                "Could not save",
                f"The device list could not be saved to {self.working_path} (see the log).\n\nQuit without saving?",
                ((YES, "Quit without saving"), (CANCEL, "Cancel")),
                CANCEL,
            )
            if answer != YES:
                return False
        self._quitting = True
        self._bridge.close()
        self.quit_requested.emit()
        self.close()
        return True

    def closeEvent(self, event) -> None:  # noqa: N802 - Qt name
        # After Enter ZMeter closing only hides the window.
        if self._entered or self._quitting or self.request_quit():
            event.accept()
        else:
            event.ignore()

    def connected_names(self) -> tuple[str, ...]:
        return tuple(d.name for d in self.session.devices() if d.status in CONNECTED_STATUSES)

    def connecting_names(self) -> tuple[str, ...]:
        """The devices whose connect is still running, in list order: a
        connect started here (status connecting) or, for a declarative
        device, one started in the device's own panel."""
        running = self._connect_running
        return tuple(
            d.name
            for d in self.session.devices()
            if d.status is DeviceStatus.CONNECTING or (running is not None and running(d.name))
        )
