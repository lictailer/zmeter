"""The Artificial Channel window (phase 2 U4): the list of artificial
channels on the left, the page of the selected one on the right.

The list itself is ``SessionChannels.artificial``
(``zcore/channels/artificial_set.py``). Every change of it goes through
``SessionChannels.change_artificial``, which refuses it for an entry that the
running scan uses, or through ``rename_artificial``.
"""

from __future__ import annotations

from collections.abc import Callable
from functools import partial

from PyQt6 import QtCore, QtWidgets

from .artificial_channel_logic import ArtificialChannelLogic
from .artificial_linear_page import ArtificialLinearPage
from .artificial_page import ArtificialPage
from .artificial_polar_page import ArtificialPolarPage

PAGES = {"linear": ArtificialLinearPage, "polar": ArtificialPolarPage}
ENTRY_ROLE = QtCore.Qt.ItemDataRole.UserRole


class ArtificialChannelsWindow(QtWidgets.QWidget):
    def __init__(self, channels, *, parent=None):
        super().__init__(parent)
        self.setWindowFlag(QtCore.Qt.WindowType.Window, True)
        self.setWindowTitle("artificial channel")
        self._channels = channels
        self._setters = channels.control_channels()
        self._getters = channels.readout_channels()
        self._history = channels.catalog.history_channels
        self.pages: dict[int, ArtificialPage] = {}

        self.entry_list = QtWidgets.QListWidget()
        self.entry_list.setToolTip("Double click a name to change it.")
        self.new_button = QtWidgets.QPushButton("New")
        self.copy_button = QtWidgets.QPushButton("Copy")
        self.rename_button = QtWidgets.QPushButton("Rename")
        self.delete_button = QtWidgets.QPushButton("Delete")
        buttons = QtWidgets.QGridLayout()
        for index, button in enumerate(
            (self.new_button, self.copy_button, self.rename_button, self.delete_button)
        ):
            buttons.addWidget(button, index // 2, index % 2)
        left = QtWidgets.QWidget()
        left_layout = QtWidgets.QVBoxLayout(left)
        left_layout.addWidget(self.entry_list)
        left_layout.addLayout(buttons)

        self.stack = QtWidgets.QStackedWidget()
        self._nothing = QtWidgets.QLabel("No artificial channel. Press New to make one.")
        self._nothing.setAlignment(QtCore.Qt.AlignmentFlag.AlignCenter)
        self.stack.addWidget(self._nothing)
        splitter = QtWidgets.QSplitter()
        splitter.addWidget(left)
        splitter.addWidget(self.stack)
        splitter.setStretchFactor(1, 1)
        splitter.setChildrenCollapsible(False)
        splitter.setSizes([190, 1066])
        self.resize(1256, 800)
        layout = QtWidgets.QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.addWidget(splitter)

        menu = QtWidgets.QMenu(self.new_button)
        for kind in self._list.types:
            menu.addAction(kind.capitalize(), lambda kind=kind: self.create(kind))
        self.new_button.setMenu(menu)
        self.copy_button.clicked.connect(self._on_copy)
        self.rename_button.clicked.connect(self._on_rename)
        self.delete_button.clicked.connect(self._on_delete)
        self.entry_list.currentItemChanged.connect(self._show_selected)
        self.entry_list.itemChanged.connect(self._on_item_edited)
        self._show_entries()

    @property
    def _list(self):
        return self._channels.artificial

    # --- the list -------------------------------------------------------

    def selected_id(self) -> int | None:
        item = self.entry_list.currentItem()
        return None if item is None else item.data(ENTRY_ROLE)

    @property
    def current_page(self) -> ArtificialPage | None:
        return self.pages.get(self.selected_id())

    def select(self, entry_id: int) -> None:
        for row in range(self.entry_list.count()):
            if self.entry_list.item(row).data(ENTRY_ROLE) == entry_id:
                self.entry_list.setCurrentRow(row)

    def _show_entries(self, selected: int | None = None) -> None:
        """Make the list and the pages match the session."""
        selected = self.selected_id() if selected is None else selected
        entries = self._list.entries
        for entry_id in set(self.pages) - {entry.entry_id for entry in entries}:
            page = self.pages.pop(entry_id)
            self.stack.removeWidget(page)
            page.deleteLater()
        for entry in entries:
            if entry.entry_id not in self.pages:
                self.pages[entry.entry_id] = page = self._make_page(entry)
                self.stack.addWidget(page)
        blocker = QtCore.QSignalBlocker(self.entry_list)
        self.entry_list.clear()
        for entry in entries:
            item = QtWidgets.QListWidgetItem(entry.name)
            item.setData(ENTRY_ROLE, entry.entry_id)
            item.setFlags(item.flags() | QtCore.Qt.ItemFlag.ItemIsEditable)
            item.setToolTip(
                f"{entry.type.capitalize()}: {', '.join(entry.channel.artificial_channels)} over "
                f"{' and '.join(entry.channel.original_channels)}"
            )
            self.entry_list.addItem(item)
        if entries:
            ids = [entry.entry_id for entry in entries]
            self.entry_list.setCurrentRow(ids.index(selected) if selected in ids else 0)
        del blocker
        self._show_selected()

    def _show_selected(self, *_args) -> None:
        page = self.current_page
        self.stack.setCurrentWidget(page or self._nothing)
        for button in (self.copy_button, self.rename_button, self.delete_button):
            button.setEnabled(page is not None)

    def _make_page(self, entry) -> ArtificialPage:
        page = PAGES[entry.type](
            ArtificialChannelLogic(entry.channel),
            self._setters,
            getter_equipment_info=self._getters,
            history_channels=self._history,
            is_busy=lambda: bool(self._channels.artificial_user(entry.entry_id)),
            change=partial(self._channels.change_artificial, entry_id=entry.entry_id),
        )
        page.logic.setParent(page)
        page.sig_configured.connect(self._show_entries)
        return page

    # --- the buttons ------------------------------------------------------

    def _change(self, mutate: Callable, entry_id: int | None = None) -> bool:
        """Change the list; False, with the reason shown, when it is refused."""
        try:
            entry = self._channels.change_artificial(mutate, entry_id)
        except Exception as exc:
            QtWidgets.QMessageBox.warning(self, "Artificial channel", str(exc))
            self._show_entries()
            return False
        self._show_entries(getattr(entry, "entry_id", None))
        return True

    def create(self, kind: str) -> None:
        """A new artificial channel of the type ``kind``."""
        self._change(lambda: self._list.create(kind))

    def _on_copy(self) -> None:
        selected = self.selected_id()
        self._change(lambda: self._list.copy(selected))

    def _on_rename(self) -> None:
        self.entry_list.editItem(self.entry_list.currentItem())

    def _on_item_edited(self, item) -> None:
        try:
            self._channels.rename_artificial(item.data(ENTRY_ROLE), item.text())
        except (ValueError, RuntimeError) as exc:
            QtWidgets.QMessageBox.warning(self, "Rename", str(exc))
        # Not inside the edit that is just ending.
        QtCore.QTimer.singleShot(0, self._show_entries)

    def _on_delete(self) -> None:
        entry = self._list.entry(self.selected_id())
        answer = QtWidgets.QMessageBox.question(
            self,
            "Delete artificial channel",
            f"Delete '{entry.name}' ({', '.join(entry.channel.artificial_channels)})? "
            "A saved config file is not deleted.",
        )
        if answer == QtWidgets.QMessageBox.StandardButton.Yes:
            self._change(lambda: self._list.remove(entry.entry_id), entry.entry_id)

    # --- the channel list of the session (``core/catalog_view.py``) --------

    def refresh_channels(self, setters: dict, getters: dict, history_channels) -> None:
        self._setters, self._getters, self._history = setters, getters, history_channels
        for page in self.pages.values():
            page.refresh_channel_choices(setters)
            page.refresh_readback_choices(getters, history_channels)

    def drafts(self) -> dict[int, tuple[str, str]]:
        """The output channels chosen on each page, set or not."""
        return {entry_id: page.chosen_outputs() for entry_id, page in self.pages.items()}

    def restore_drafts(self, drafts: dict[int, tuple[str, str]]) -> None:
        for entry_id, outputs in drafts.items():
            if entry_id in self.pages:
                self.pages[entry_id].choose_outputs(outputs)
