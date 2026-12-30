"""The popup that chooses the getters of one scan level (phase 2 U6).

Left the devices, right the channels of the selected one with a tick each. A
tick applies at once. The popup only shows ``GetterGroup`` objects and reports
clicks; ``AllLevelSetting`` (``core/all_level.py``) knows the levels.
"""

from __future__ import annotations

from dataclasses import dataclass

from PyQt6 import QtCore, QtWidgets


@dataclass(frozen=True)
class GetterChoice:
    """One channel: ``token`` is what the scan stores, ``text`` what is shown.
    ``missing``: it is recorded but no longer exists. ``blocked``: the reason
    why this level cannot record it."""

    token: str
    text: str
    recorded: bool = False
    missing: bool = False
    blocked: str = ""


@dataclass(frozen=True)
class GetterGroup:
    """One entry of the left column."""

    name: str
    choices: tuple[GetterChoice, ...]

    @property
    def text(self) -> str:
        return f"{self.name} ({sum(choice.recorded for choice in self.choices)})"


class GetterPopup(QtWidgets.QFrame):
    sig_ticked = QtCore.pyqtSignal(str, bool)  # token, on
    sig_clear_all = QtCore.pyqtSignal()

    def __init__(self, parent=None):
        super().__init__(parent, QtCore.Qt.WindowType.Popup)
        self.setFrameShape(QtWidgets.QFrame.Shape.StyledPanel)
        self.groups: tuple[GetterGroup, ...] = ()
        self.boxes: dict[str, QtWidgets.QCheckBox] = {}  # of the selected device
        self.title = QtWidgets.QLabel()
        self.clear_button = QtWidgets.QPushButton("Clear all")
        self.clear_button.setToolTip("Remove every getter of this level.")
        self.device_list = QtWidgets.QListWidget()
        self.channel_area = QtWidgets.QScrollArea()
        self.channel_area.setWidgetResizable(True)
        top = QtWidgets.QHBoxLayout()
        top.addWidget(self.title, 1)
        top.addWidget(self.clear_button)
        columns = QtWidgets.QHBoxLayout()
        columns.addWidget(self.device_list, 2)
        columns.addWidget(self.channel_area, 3)
        layout = QtWidgets.QVBoxLayout(self)
        layout.addLayout(top)
        layout.addLayout(columns)
        self.resize(640, 420)
        self.clear_button.clicked.connect(self.sig_clear_all)
        self.device_list.currentRowChanged.connect(self._show_channels)

    def open_below(self, button: QtWidgets.QWidget) -> None:
        """Show the popup under ``button``, inside the screen."""
        corner = button.mapToGlobal(QtCore.QPoint(0, button.height()))
        screen = button.screen().availableGeometry()
        x = min(corner.x(), screen.right() - self.width())
        y = min(corner.y(), screen.bottom() - self.height())
        self.move(max(x, screen.left()), max(y, screen.top()))
        self.show()

    def show_groups(self, title: str, groups) -> None:
        """Show ``groups``; the selected device stays selected."""
        selected = self.selected_name()
        self.title.setText(title)
        self.groups = tuple(groups)
        names = [group.name for group in self.groups]
        blocker = QtCore.QSignalBlocker(self.device_list)
        self.device_list.clear()
        for group in self.groups:
            item = QtWidgets.QListWidgetItem(group.text)
            if any(choice.missing for choice in group.choices):
                item.setForeground(QtCore.Qt.GlobalColor.red)
            self.device_list.addItem(item)
        if names:
            self.device_list.setCurrentRow(names.index(selected) if selected in names else 0)
        del blocker
        self.clear_button.setEnabled(any(c.recorded for g in self.groups for c in g.choices))
        self._show_channels()

    def selected_name(self) -> str:
        row = self.device_list.currentRow()
        return self.groups[row].name if 0 <= row < len(self.groups) else ""

    def _show_channels(self, *_args) -> None:
        row = self.device_list.currentRow()
        choices = self.groups[row].choices if 0 <= row < len(self.groups) else ()
        if list(self.boxes) != [choice.token for choice in choices]:
            self._make_boxes(choices)
        for choice in choices:
            box = self.boxes[choice.token]
            blocker = QtCore.QSignalBlocker(box)
            box.setChecked(choice.recorded)
            del blocker
            box.setEnabled(not choice.blocked or choice.recorded)
            box.setText(f"{choice.text}: {choice.blocked}" if choice.blocked else choice.text)
            box.setStyleSheet("color: red" if choice.missing else "")
            box.setToolTip(
                f"'{choice.token}' is not available on this setup. Untick it to remove it."
                if choice.missing
                else choice.blocked
            )

    def _make_boxes(self, choices) -> None:
        self.boxes = {}
        column = QtWidgets.QWidget()
        layout = QtWidgets.QVBoxLayout(column)
        for choice in choices:
            box = QtWidgets.QCheckBox()
            box.toggled.connect(lambda on, token=choice.token: self.sig_ticked.emit(token, on))
            self.boxes[choice.token] = box
            layout.addWidget(box)
        layout.addStretch(1)
        # Not deleted at once: this may run inside the click of an old box.
        old = self.channel_area.takeWidget()
        if old is not None:
            old.deleteLater()
        self.channel_area.setWidget(column)
