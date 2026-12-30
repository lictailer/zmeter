"""Device panels during a scan: naming a change made on a panel, and the label
that says the live readings are paused.

Every panel has a ``panel_changed(str)`` signal. It is emitted on the GUI thread
after a setting was changed from the panel, with a text such as ``sensitivity
changed to 100 mV``; a running scan writes it to its log together with the
point number.

An older device's logic emits ``sig_panel_job(name, value)`` when a job started
from its panel has finished without an error, and its panel calls
``forward_panel_jobs`` once. Jobs that only read, connect or disconnect are not
changes and are left out.
"""

from __future__ import annotations

from PyQt6 import QtWidgets

PAUSED_TEXT = "Live readings paused during scan"

# Job names that set one value: "set_sensitivity" is a change of "sensitivity".
_SET_PREFIXES = ("panel_set_", "set_", "change_", "write_", "setup_", "apply_")
# Job names that do something to the device without naming a setting.
_ACTION_PREFIXES = (
    "auto_", "float_", "home", "move_", "ramp_", "reset", "select_", "start_", "stop_", "switch_", "turn_",
)


def widget_text(widget) -> str:
    """What the user reads in an editor: the entry of a list, the number with
    its unit, or on/off."""
    if isinstance(widget, QtWidgets.QComboBox):
        return widget.currentText()
    if isinstance(widget, QtWidgets.QAbstractButton):
        return "on" if widget.isChecked() else "off"
    return widget.text()  # spin boxes include their unit


def _value_text(value) -> str:
    if isinstance(value, bool):
        return "on" if value else "off"
    if isinstance(value, float):
        return f"{value:.6g}"
    if isinstance(value, tuple):
        return " ".join(map(_value_text, value))
    return str(value)


def change_text(job: str, value=None) -> str:
    """The change a panel job made (``set_time_constant``, ``1 s`` gives
    ``time constant changed to 1 s``), or an empty text when it changed
    nothing. ``value`` may be a tuple of arguments."""
    if value == ():
        value = None
    for prefix in _SET_PREFIXES:
        if job.startswith(prefix):
            name = job[len(prefix):].replace("_", " ")
            if value is None:
                return name if name.startswith("auto ") else f"{name} changed"
            return f"{name} changed to {_value_text(value)}"
    if job.startswith(_ACTION_PREFIXES):
        words = job.replace("_", " ")
        return words if value is None else f"{words} {_value_text(value)}"
    return ""


def forward_panel_jobs(panel, editors=None) -> None:
    """Emit ``panel.panel_changed`` for the finished jobs of ``panel.logic``.

    ``editors`` maps a job name to the widget that shows its value (or to a
    function returning the text), for a value the logic only knows as an
    index."""
    editors = editors or {}

    def forward(job, value):
        editor = editors.get(job)
        if editor is not None:
            value = editor() if callable(editor) else widget_text(editor)
        text = change_text(job, value)
        if text:
            panel.panel_changed.emit(text)

    panel.logic.sig_panel_job.connect(forward)


def add_paused_label(panel) -> QtWidgets.QLabel:
    """A hidden ``PAUSED_TEXT`` label at the top of ``panel`` (whose layout is
    vertical); the panel shows it while a scan pauses its live readings."""
    label = QtWidgets.QLabel(PAUSED_TEXT, panel)
    label.setObjectName("scan_paused")
    label.setStyleSheet("color: #ffb74d;")
    label.hide()
    panel.layout().insertWidget(0, label)
    return label
