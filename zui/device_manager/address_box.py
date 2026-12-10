"""The editable address dropdown of one device (ADR 005, decision 4).

Typing always works. The list shows the choices of
``zcore.device_config.address_choices``: a "Found" group (the last Search)
and a "Known" group (devices/known_addresses.json), with their labels and
marks. Group headers and patterns that matched nothing are shown but
cannot be picked; picking a line puts only its address in the field. The
mouse wheel never changes the address.
"""

from __future__ import annotations

from PyQt6 import QtCore, QtGui, QtWidgets

from zcore.device_config import AddressChoice

ADDRESS_ROLE = QtCore.Qt.ItemDataRole.UserRole + 1

GROUP_TITLES = {"found": "Found (last Search)", "known": "Known addresses"}


class AddressBox(QtWidgets.QComboBox):
    """``committed(text)`` is emitted when the operator picks a line or
    finishes typing, and the text differs from the address shown before."""

    committed = QtCore.pyqtSignal(str)

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setEditable(True)
        self.setInsertPolicy(QtWidgets.QComboBox.InsertPolicy.NoInsert)
        self.setSizeAdjustPolicy(QtWidgets.QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
        self.setMinimumContentsLength(18)
        self._address = ""
        self._choices: tuple[AddressChoice, ...] = ()
        self.activated.connect(self._on_activated)
        self.lineEdit().editingFinished.connect(self._on_edited)
        # The wheel never changes an address: scrolling the device table over
        # this column must not pick another instrument's address.
        self.setFocusPolicy(QtCore.Qt.FocusPolicy.StrongFocus)

    def wheelEvent(self, event):  # noqa: N802 - Qt name
        event.ignore()  # the table scrolls instead

    @property
    def address(self) -> str:
        return self._address

    @property
    def choices(self) -> tuple[AddressChoice, ...]:
        return self._choices

    def set_state(self, address, choices=()) -> None:
        """Show ``address`` and offer ``choices``; emits nothing."""
        self._address = "" if address is None else str(address)
        self._choices = tuple(choices)
        blocker = QtCore.QSignalBlocker(self)
        self.clear()
        model = self.model()
        group = None
        for choice in self._choices:
            if choice.group != group:
                group = choice.group
                self.addItem(GROUP_TITLES.get(group, group))
                header = model.item(self.count() - 1)
                header.setFlags(QtCore.Qt.ItemFlag.NoItemFlags)
                font = header.font()
                font.setBold(True)
                header.setFont(font)
            self.addItem("    " + choice.text)
            item = model.item(self.count() - 1)
            item.setData(choice.address, ADDRESS_ROLE)
            item.setToolTip(choice.text)
            if not choice.selectable:
                item.setFlags(item.flags() & ~QtCore.Qt.ItemFlag.ItemIsEnabled)
                item.setToolTip(f"{choice.address}: a pattern; it matched nothing in the last Search")
        self.setCurrentIndex(-1)
        self.setEditText(self._address)
        del blocker

    def pick(self, address: str) -> None:
        """Pick ``address`` as the operator would (tests, the Add dialog)."""
        self.setEditText(address)
        self._commit(address)

    def _on_activated(self, index: int) -> None:
        address = self.itemData(index, ADDRESS_ROLE)
        if address is None:
            self.setEditText(self._address)
            return
        self.setEditText(str(address))
        self._commit(str(address))

    def _on_edited(self) -> None:
        self._commit(self.currentText())

    def _commit(self, text: str) -> None:
        text = text.strip()
        if text == self._address:
            return
        self._address = text
        self.committed.emit(text)


def style_status(item: QtWidgets.QTableWidgetItem, status: str) -> None:
    """Colour a status cell (shared by the window's table)."""
    colours = {
        "connected": "#1b7f2a",
        "connected (not verified)": "#8a6d00",
        "connecting": "#1f5fbf",
        "failed": "#b00020",
        "wrong instrument": "#b00020",
        "build failed": "#b00020",
    }
    colour = colours.get(status)
    item.setForeground(QtGui.QBrush(QtGui.QColor(colour)) if colour else QtGui.QBrush())
