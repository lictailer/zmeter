"""The name box of one device in the Device Manager's table.

One line that is always visible. Enter, or leaving the box, applies the name;
Esc restores it. A name that is empty, not valid or already used turns red
while it is typed; it is not applied, and the old name returns when the box
is left. The box is read-only while the device cannot be renamed.
"""

from __future__ import annotations

from collections.abc import Callable

from PyQt6 import QtCore, QtGui, QtWidgets

BAD_NAME_STYLE = "QLineEdit { background: #ffd6d6; color: black; }"


class NameBox(QtWidgets.QLineEdit):
    """``committed(new name)`` is emitted when a valid, different name is
    applied; ``problem_changed(text)`` with the reason of a red name being
    typed, "" when there is none (any more)."""

    committed = QtCore.pyqtSignal(str)
    problem_changed = QtCore.pyqtSignal(str)

    def __init__(self, check: Callable[[str], str], parent=None):
        """``check(text)`` returns why the box's device cannot get the name
        ``text``, or ""."""
        super().__init__(parent)
        self._check = check
        self._name = ""
        self._row_problem = ""
        self._typed_problem = ""
        self._tip = ""
        self.textEdited.connect(self._on_edited)
        self.returnPressed.connect(self._on_return)

    @property
    def name(self) -> str:
        """The device's name, whatever is being typed."""
        return self._name

    @property
    def problem(self) -> str:
        """Why the box is red now, or ""."""
        return self._typed_problem or self._row_problem

    def set_state(self, name: str, *, editable: bool, problem: str = "", tip: str = "") -> None:
        """Show ``name``; ``problem`` marks the row's own name red. A name
        that is being typed stays."""
        typing = self.isModified() and self.hasFocus() and editable and name == self._name
        self._name = name
        self._row_problem = problem
        self._tip = tip
        self.setReadOnly(not editable)
        if not typing:
            self.restore()

    def restore(self) -> None:
        """Show the device's name again and drop what was typed."""
        if self.text() != self._name:
            self.setText(self._name)
        self.setModified(False)
        if not self.hasFocus():
            self.setCursorPosition(0)  # a long name shows its beginning
        self._set_typed_problem("")

    def _on_edited(self, text: str) -> None:
        text = text.strip()
        self._set_typed_problem("" if text == self._name else self._check(text))

    def _set_typed_problem(self, problem: str) -> None:
        changed = problem != self._typed_problem
        self._typed_problem = problem
        self.setStyleSheet(BAD_NAME_STYLE if self.problem else "")
        self.setToolTip(problem or self._tip)
        if changed:
            self.problem_changed.emit(problem)

    def _apply(self) -> bool:
        """Emit the typed name when it is good. False when it is not."""
        text = self.text().strip()
        if self.isReadOnly() or text == self._name:
            return False
        problem = self._check(text)
        if problem:
            self._set_typed_problem(problem)
            return False
        self.setModified(False)  # applied once, also when the box is left next
        self.committed.emit(text)
        return True

    def _on_return(self) -> None:
        self._apply()

    def keyPressEvent(self, event: QtGui.QKeyEvent) -> None:  # noqa: N802 - Qt name
        if event.key() == QtCore.Qt.Key.Key_Escape:
            self.restore()
            event.accept()
            return
        super().keyPressEvent(event)

    def focusOutEvent(self, event: QtGui.QFocusEvent) -> None:  # noqa: N802 - Qt name
        super().focusOutEvent(event)
        if event.reason() == QtCore.Qt.FocusReason.PopupFocusReason:
            return  # its own context menu (Copy, Paste)
        if self.isModified():
            self._apply()
        self.restore()
