"""Add device: pick a driver, a name and an address (ADR 005)."""

from __future__ import annotations

from collections.abc import Callable, Sequence

from PyQt6 import QtWidgets

from zcore.device_config import AddressChoice, DriverInfo, default_device_name, new_name_problem

from .address_box import AddressBox


class AddDeviceDialog(QtWidgets.QDialog):
    """``helper(driver_info)`` returns ``(choices, default_address)`` for the
    address field; ``taken`` are the names already in the list. After
    ``exec()`` the choice is in ``driver``, ``name`` and ``address``."""

    def __init__(
        self,
        drivers: Sequence[DriverInfo],
        taken: Sequence[str],
        helper: Callable[[DriverInfo], tuple[tuple[AddressChoice, ...], str]],
        parent=None,
    ):
        super().__init__(parent)
        self.setWindowTitle("Add device")
        self._drivers = {info.driver_id: info for info in drivers}
        self._taken = tuple(taken)
        self._helper = helper
        self._name_edited = False

        self.driver_box = QtWidgets.QComboBox(self)
        for info in drivers:
            self.driver_box.addItem(info.driver_id, info.driver_id)
        self.name_edit = QtWidgets.QLineEdit(self)
        self.address_box = AddressBox(self)
        self.hint_label = QtWidgets.QLabel(self)
        self.hint_label.setWordWrap(True)
        self.error_label = QtWidgets.QLabel(self)
        self.error_label.setStyleSheet("color: #b00020")
        self.buttons = QtWidgets.QDialogButtonBox(
            QtWidgets.QDialogButtonBox.StandardButton.Ok | QtWidgets.QDialogButtonBox.StandardButton.Cancel,
            parent=self,
        )
        form = QtWidgets.QFormLayout(self)
        form.addRow("Driver", self.driver_box)
        form.addRow("Name", self.name_edit)
        form.addRow("Address", self.address_box)
        form.addRow("", self.hint_label)
        form.addRow(self.error_label)
        form.addRow(self.buttons)

        self.driver_box.currentIndexChanged.connect(self._driver_changed)
        self.name_edit.textEdited.connect(self._name_typed)
        self.name_edit.textChanged.connect(self._validate)
        self.buttons.accepted.connect(self.accept)
        self.buttons.rejected.connect(self.reject)
        self._driver_changed()

    @property
    def driver(self) -> str:
        return str(self.driver_box.currentData() or "")

    @property
    def name(self) -> str:
        return self.name_edit.text().strip()

    @property
    def address(self) -> str:
        return self.address_box.currentText().strip()

    def select_driver(self, driver_id: str) -> None:
        index = self.driver_box.findData(driver_id)
        if index < 0:
            raise KeyError(driver_id)
        self.driver_box.setCurrentIndex(index)

    def problem(self) -> str:
        return new_name_problem(self.name, self._taken)

    def accept(self) -> None:
        if self.problem():
            self._validate()
            return
        super().accept()

    def _driver_changed(self, *_args) -> None:
        info = self._drivers.get(self.driver)
        if info is None:
            return
        if not self._name_edited:
            self.name_edit.setText(default_device_name(info.driver_id, self._taken))
        choices, default = self._helper(info)
        self.address_box.set_state(default, choices)
        hint = info.address_hint or ""
        kind = info.address_kind or "none"
        self.hint_label.setText(f"{hint} (address kind: {kind})" if hint else f"Address kind: {kind}")

    def _name_typed(self, _text: str) -> None:
        self._name_edited = True

    def _validate(self, *_args) -> None:
        problem = self.problem()
        self.error_label.setText(problem)
        ok = self.buttons.button(QtWidgets.QDialogButtonBox.StandardButton.Ok)
        ok.setEnabled(not problem)
        ok.setToolTip(problem)  # why OK is greyed out
