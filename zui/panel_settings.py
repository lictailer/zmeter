"""Numbers of an older device panel that ZMeter keeps for the user: ramps,
waits and protection values (experience update part 3, item 4.2).

A panel lists them as ``PanelSetting`` and adds one ``PanelSettingsBox``. The
Device Manager gives each panel its place in ``config/settings.json`` through
``use_saved_settings`` (``zcore/saved_settings.py``); a panel without one works
with the defaults. A change is used at once and saved at once.
"""

from __future__ import annotations

import math
from collections.abc import Callable, Sequence
from dataclasses import dataclass

from PyQt6 import QtWidgets

from zcore.saved_settings import SavedSettings, SettingsGroup


@dataclass(frozen=True)
class PanelSetting:
    """``apply(value)`` makes the device use the number. It is called with the
    saved or default number before the device connects, and at every change;
    what it raises is shown in the box and the number is still saved."""

    key: str
    label: str
    unit: str
    default: float
    minimum: float
    maximum: float
    apply: Callable[[float], None]
    tip: str = ""

    def valid(self, value) -> bool:
        return (
            isinstance(value, (int, float))
            and not isinstance(value, bool)
            and math.isfinite(value)
            and self.minimum <= value <= self.maximum
        )

    @property
    def range_text(self) -> str:
        return f"{self.minimum:g} to {self.maximum:g} {self.unit}"


class PanelSettingsBox(QtWidgets.QGroupBox):
    """One line per setting. ``panel`` has the ``panel_changed`` signal."""

    def __init__(self, panel, settings: Sequence[PanelSetting]):
        super().__init__("Saved settings", panel)
        self._panel = panel
        self.settings = tuple(settings)
        self.values: dict[str, float] = {}
        self.editors: dict[str, QtWidgets.QLineEdit] = {}
        grid = QtWidgets.QGridLayout(self)
        for row, setting in enumerate(self.settings):
            editor = QtWidgets.QLineEdit()
            tip = f"{setting.tip} {setting.range_text}, default {setting.default:g}.".strip()
            for column, widget in enumerate(
                (QtWidgets.QLabel(setting.label), editor, QtWidgets.QLabel(setting.unit))
            ):
                widget.setToolTip(tip)
                grid.addWidget(widget, row, column)
            editor.editingFinished.connect(lambda one=setting: self._on_edited(one))
            self.editors[setting.key] = editor
        self.message = QtWidgets.QLabel()
        self.message.setWordWrap(True)
        self.message.setStyleSheet("color: #b00020")
        self.message.hide()
        grid.addWidget(self.message, len(self.settings), 0, 1, 3)
        self.use(SavedSettings().group())

    def use(self, group: SettingsGroup) -> None:
        """Take the saved numbers of ``group``."""
        self._group = group
        refused = []
        for setting in self.settings:
            value = group.get(setting.key, setting.default)
            if not setting.valid(value):
                refused.append(f"{setting.label}: the saved {value!r} is not {setting.range_text}")
                value = setting.default
            self._set(setting, float(value))
        self._show("; ".join(refused) + ". The default is used." if refused else "")

    def _set(self, setting: PanelSetting, value: float) -> None:
        self.values[setting.key] = value
        self.editors[setting.key].setText(f"{value:g}")
        setting.apply(value)

    def _on_edited(self, setting: PanelSetting) -> None:
        editor, before = self.editors[setting.key], self.values[setting.key]
        text = editor.text().strip().replace(",", ".")
        if text == f"{before:g}":
            editor.setText(text)
            return
        try:
            value = float(text)
        except ValueError:
            value = math.nan
        if not setting.valid(value):
            editor.setText(f"{before:g}")
            self._show(f"{setting.label} not changed: enter {setting.range_text}.")
            return
        problem = ""
        try:
            self._set(setting, value)
        except Exception as exc:
            problem = f"{setting.label} saved, but the device did not take it now: {exc}"
        self._group.set(setting.key, value, setting.default)
        self._show(problem)
        self._panel.panel_changed.emit(f"{setting.label} changed to {value:g} {setting.unit}")

    def _show(self, text: str) -> None:
        self.message.setText(text)
        self.message.setVisible(bool(text))
