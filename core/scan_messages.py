"""The scan window's message line and the plain sentences it shows.

The scan window never opens a popup for a refused click; its log box sits on
the settings tab and is hidden while a plot tab is open.  ``MessageLine`` is
one line under the tabs that stays visible on every tab and shows the latest
notice.  The functions below turn log-style texts into one plain sentence for
that line; the log box keeps its own wording.
"""

import os
import re

from PyQt6 import QtCore, QtWidgets


MAX_QUESTION_LINES = 20


class MessageLine(QtWidgets.QLabel):
    """One line that shows the latest notice of a window.

    Text that does not fit is cut with "..."; the tooltip holds the full text.
    """

    _COLORS = {"WARNING": "#c62828", "ERROR": "#c62828"}

    def __init__(self, parent=None):
        super().__init__(parent)
        self._message = ""
        self.setObjectName("message_line")
        self.setTextFormat(QtCore.Qt.TextFormat.PlainText)
        # A long message must never widen the window: the label takes the
        # width it gets and keeps the height of one text line.
        self.setSizePolicy(
            QtWidgets.QSizePolicy.Policy.Ignored,
            QtWidgets.QSizePolicy.Policy.Fixed,
        )
        self.setFixedHeight(self.fontMetrics().height() + 6)

    def message(self):
        """The full text of the shown notice ("" when the line is empty)."""
        return self._message

    def show_message(self, message, level="INFO"):
        """Show ``message`` as the latest notice; WARNING and ERROR are red."""
        self._message = " ".join(str(message).split())
        color = self._COLORS.get(str(level).upper())
        self.setStyleSheet(f"color: {color};" if color else "")
        self.setToolTip(self._message)
        self._show_elided()

    def clear_message(self):
        self.show_message("")

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self._show_elided()

    def _show_elided(self):
        width = max(0, self.contentsRect().width())
        self.setText(
            self.fontMetrics().elidedText(
                self._message, QtCore.Qt.TextElideMode.ElideRight, width
            )
        )


def ask_run_anyway(parent, title, lines) -> bool:
    """Ask before a start whose points partly lie outside a limit. ``lines``
    names each channel with its count. Cancel is the default."""
    box = QtWidgets.QMessageBox(parent)
    box.setIcon(QtWidgets.QMessageBox.Icon.Question)
    box.setWindowTitle(title)
    box.setText(
        "Some points are outside a limit. They will not be set, and their "
        "readings will be NaN:"
    )
    shown = list(lines[:MAX_QUESTION_LINES])
    if len(lines) > len(shown):
        shown.append(f"... and {len(lines) - len(shown)} more")
    box.setInformativeText("\n".join(shown))
    run = box.addButton("Run anyway", QtWidgets.QMessageBox.ButtonRole.AcceptRole)
    cancel = box.addButton(QtWidgets.QMessageBox.StandardButton.Cancel)
    box.setDefaultButton(cancel)
    box.exec()
    return box.clickedButton() is run


def refused_write_lines(logic):
    """The report at the end of a scan: how many points of each channel a
    limit refused, and the refused "manual set before/after" writes."""
    lines = [
        f"[Skipped points] {channel}: {refused.count} point(s) not set, recorded as "
        f"NaN; first {refused.value}: {refused.reason}"
        for channel, refused in logic.refused_points.items()
    ]
    lines.extend(
        f"[Manual set] {channel} = {value} was not set: {reason}"
        for (channel, value), reason in logic.refused_manual_sets.items()
    )
    return lines


def _reason(error):
    """An error's own text without quotes or a final full stop."""
    if isinstance(error, KeyError) and error.args:
        text = str(error.args[0])
    else:
        text = str(error)
    text = " ".join(text.split()).rstrip(".")
    return text or type(error).__name__


# ----------------------------------------------------------------- loading --

def load_failure_notice(path, error):
    """One sentence for a file that could not be read as JSON or as a scan."""
    name = os.path.basename(str(path))
    if isinstance(error, OSError):
        return f"Cannot load '{name}': the file could not be opened ({_reason(error)})."
    if isinstance(error, UnicodeDecodeError) or type(error).__name__ == "JSONDecodeError":
        return f"Cannot load '{name}': it is not a readable JSON file."
    return f"Cannot load '{name}': {_reason(error)}."


_LINEAR_KEYS = ("start", "end", "step", "mid", "span", "points")


def scan_file_problem(info):
    """Why ``info`` (a parsed JSON object) cannot be shown as a scan, or None.

    Checks only what the scan window needs to rebuild its level editor and
    plots, so a file is refused before anything in the window is replaced.
    """
    if not isinstance(info, dict):
        return "it does not hold a scan"
    levels = info.get("levels")
    if not isinstance(levels, dict):
        if isinstance(info.get("items"), list):
            return "it is a queue file, not a scan"
        if "scan_file" in info and "questionnaire" in info:
            return "it holds questionnaire answers, not a scan"
        return "it is not a scan file (it has no levels)"
    for level_key, level in levels.items():
        if not isinstance(level, dict):
            return f"its {level_key} is not a scan level"
        for key, kind in (("setters", dict), ("getters", list), ("setting_method", str)):
            if not isinstance(level.get(key), kind):
                return f"its {level_key} has no usable '{key}' entry"
        for setter_key, setter in level["setters"].items():
            linear = setter.get("linear_setting") if isinstance(setter, dict) else None
            if (
                not isinstance(linear, dict)
                or any(key not in linear for key in _LINEAR_KEYS)
                or any(key not in setter for key in ("channel", "explicit", "explicit_setting"))
            ):
                if isinstance(linear, dict) and "points" in linear and "span" not in linear:
                    return f"{setter_key} of its {level_key} cannot be a sweep with {linear['points']!r} points"
                return f"{setter_key} of its {level_key} is incomplete"
    plots = info.get("plots")
    if not isinstance(plots, dict) or any(
        not isinstance(plots.get(key), dict) for key in ("line_plots", "image_plots")
    ):
        return "it has no plot settings"
    # A name of null loads as an empty name; a missing name or one that is
    # not text would fail after the window was already rebuilt.
    if "name" not in info:
        return "it has no scan name"
    if info["name"] is not None and not isinstance(info["name"], str):
        return "its scan name is not text"
    return None


# ------------------------------------------------------------- scan errors --

_OPERATION_TEXT = {
    "write": "writing {channel} failed",
    "read": "reading {channel} failed",
    "array_read": "reading {channel} failed",
    "manual_before": "the manual set of {channel} before the level failed",
    "manual_after": "the manual set of {channel} after the level failed",
}
_ERROR_TYPE_PREFIX = re.compile(r"^[A-Za-z_][\w.]*(?:Error|Exception|Warning): ")


def _without_error_type(text):
    text = _ERROR_TYPE_PREFIX.sub("", " ".join(str(text).split()), count=1)
    if len(text) >= 2 and text[0] == text[-1] and text[0] in "'\"":
        text = text[1:-1]
    return text.rstrip(".")


def scan_error_notice(error_message):
    """One sentence for an error that ended a running scan.

    The scan engine reports ``operation=...; channel=...; cause=Type: text``;
    the sentence names what failed, on which channel, and the device's reason.
    """
    text = str(error_message)
    operation = re.search(r"operation=(\w+)", text)
    cause = re.search(r"cause=(.*)$", text, re.S)
    if operation and cause:
        channel = re.search(r"channel=(.*?)(?:; value=|; cause=)", text, re.S)
        template = _OPERATION_TEXT.get(operation.group(1), "a device call for {channel} failed")
        what = template.format(channel=channel.group(1) if channel else "a channel")
        return f"The scan stopped: {what} ({_without_error_type(cause.group(1))})."
    return f"The scan stopped with an error: {_without_error_type(text)}."


def _failed_devices(error):
    """"'name' (reason), ..." for a device switch error that names its devices."""
    failures = getattr(getattr(error, "report", None), "failures", None) or ()
    parts = []
    for failure in failures:
        device = getattr(failure, "device_id", None)
        if device is None:
            return ""
        detail = " ".join(str(getattr(failure, "message", "") or "").split()).rstrip(".")
        parts.append(f"'{device}' ({detail})" if detail else f"'{device}'")
    return ", ".join(parts)


def start_failure_notice(error):
    """One sentence for a scan that did not start."""
    devices = _failed_devices(error)
    if devices:
        return (
            f"The scan did not start: device {devices} could not be switched to "
            "scan mode. Nothing was measured or saved. Check the device panel, "
            "then start again."
        )
    return f"The scan did not start: {_reason(error)}. Nothing was measured or saved."


def devices_not_restored_notice(error):
    """One sentence for devices left in scan mode after a scan or a failed start."""
    devices = _failed_devices(error)
    if devices:
        return (
            f"Device {devices} could not be switched back from scan mode. "
            "Check the device panel."
        )
    return (
        "The devices of the scan could not be switched back from scan mode: "
        f"{_reason(error)}. Check their panels."
    )


# ---------------------------------------------------------------- scan end --

_FINISH_TEXT = {
    "completed": "Scan finished.",
    "stopped by user": "Scan stopped.",
    "stopped for restart": "Scan stopped to start again.",
}
_OUTPUT_NOTICES = (
    ("PPT save failed", "The PPT slides could not be added."),
    ("PPT backup skipped: backup path is empty", "No backup copy was made: the backup path is empty."),
    ("JSON backup skipped: backup path is empty", "No backup copy was made: the backup path is empty."),
    ("PPT backup skipped: drive Z:", "No backup copy was made: drive Z: was not found."),
    ("JSON backup skipped: drive Z:", "No backup copy was made: drive Z: was not found."),
    ("PPT backup failed", "The backup copy could not be written."),
    ("JSON backup failed", "The backup copy could not be written."),
)
_RECOVERY_SAVED = "Recovery JSON saved: "
_COVERED_BY_DATA_SENTENCE = (
    _RECOVERY_SAVED,
    "Manual save canceled",
    "Manual save failed",
    "Recovery JSON save failed",
    "Primary JSON path preparation failed",
)


def output_problem_notices(messages):
    """Plain sentences for the WARNING/ERROR lines of an output job, in order."""
    notices = []
    for level, text in messages:
        if level == "INFO" or text.startswith(_COVERED_BY_DATA_SENTENCE):
            continue
        for prefix, notice in _OUTPUT_NOTICES:
            if text.startswith(prefix):
                break
        else:
            notice = "See the log on the settings tab for a problem while saving."
        if notice not in notices:
            notices.append(notice)
    return notices


def finish_notice(status, error_notice, json_path, messages):
    """The line shown when a scan has ended and its outputs are written.

    ``status`` is the finish status of the scan log, ``error_notice`` the
    sentence shown when the scan failed, ``messages`` the (level, text) log
    lines of the output job.
    """
    if status == "error":
        parts = [error_notice or "The scan stopped with an error."]
    else:
        parts = [_FINISH_TEXT.get(status, "Scan ended.")]
    recovery = [
        text[len(_RECOVERY_SAVED):]
        for _level, text in messages
        if text.startswith(_RECOVERY_SAVED)
    ]
    if json_path:
        parts.append(f"Data saved as {os.path.basename(json_path)}.")
    elif recovery:
        parts.append(f"Data saved only as a recovery file: {recovery[-1]}.")
    else:
        parts.append("The data was NOT saved; see the log on the settings tab.")
    parts.extend(output_problem_notices(messages))
    return " ".join(parts)
