from .nested_menu import NestedMenu
import copy
import math
import sys

import numpy as np
from PyQt6 import QtCore, QtWidgets, uic

from .scan_info import ScanInfo
from .widget_helpers import is_float


class LinearSetting(QtWidgets.QWidget):
    sig_info_changed = QtCore.pyqtSignal(object)
    # One plain sentence when a typed value was not taken over.
    sig_message = QtCore.pyqtSignal(str)

    def __init__(self, info=None):
        super(LinearSetting, self).__init__()
        uic.loadUi("core/ui/linear_setting.ui", self)
        if info == None:
            self.info = copy.deepcopy(ScanInfo['levels']['level0']['setters']['setter0']["linear_setting"])
        else:
            self.info = info
        self.widgets = [self.start_le, self.end_le, self.step_le, self.mid_le, self.span_le, self.points_le,]
        self.set_info(self.info)
        self.start_le.editingFinished.connect(self.when_start_editingFinished)
        self.end_le.editingFinished.connect(self.when_end_editingFinished)
        self.step_le.editingFinished.connect(self.when_step_editingFinished)
        self.mid_le.editingFinished.connect(self.when_mid_editingFinished)
        self.span_le.editingFinished.connect(self.when_span_editingFinished)
        self.points_le.editingFinished.connect(self.when_points_textEdited)

    def set_info(self, info):
        self.info = info
        self.update_ui()

    def _refuse(self, message):
        """Keep the previous values, show them again, and say why."""
        self._show_values()
        self.sig_message.emit(message)

    def _typed_number(self, box, label, nan_allowed=False):
        """The number typed in ``box``, or None after refusing it.

        Infinite values are refused.  ``nan`` is taken over where
        ``nan_allowed`` is set: a NaN sweep tells the scan to leave the
        channel alone.
        """
        text = box.text().strip()
        if is_float(text):
            number = float(text)
            if math.isfinite(number) or (nan_allowed and math.isnan(number)):
                return number
        self._refuse(f"{label} must be a number; the previous value stays.")
        return None

    def _take_over(self, changes):
        """Apply ``changes`` only when they give a sweep that can be built."""
        candidate = {**self.info, **changes}
        try:
            destinations = np.linspace(
                candidate['start'], candidate['end'], candidate['points']
            )
        except (ValueError, TypeError, MemoryError, OverflowError):
            self._refuse(
                f"A sweep with {float(candidate['points']):g} points cannot be built; "
                "the previous values stay."
            )
            return
        self.info.update(changes)
        self.info['destinations'] = destinations
        self._show_values()
        self.sig_info_changed.emit(self.info)

    @staticmethod
    def _step_for(span, points):
        # One point has no step (the sweep is the start value only).
        return span / (points - 1) if points > 1 else 0

    def when_start_editingFinished(self):
        start = self._typed_number(self.start_le, "Start", nan_allowed=True)
        if start is None:
            return
        span = self.info['end'] - start
        self._take_over({
            'start': start,
            'mid': (start + self.info['end']) / 2,
            'span': span,
            'step': self._step_for(span, self.info['points']),
        })

    def when_end_editingFinished(self):
        end = self._typed_number(self.end_le, "End", nan_allowed=True)
        if end is None:
            return
        span = end - self.info['start']
        self._take_over({
            'end': end,
            'mid': (self.info['start'] + end) / 2,
            'span': span,
            'step': self._step_for(span, self.info['points']),
        })

    def when_step_editingFinished(self):
        step = self._typed_number(self.step_le, "Step")
        if step is None:
            return
        span = self.info['span']
        if step == 0:
            self._refuse("Step must not be 0; the previous value stays.")
            return
        if span == 0:
            self._refuse(
                "Step cannot be set while start and end are equal. "
                "Change start or end, or set the number of points."
            )
            return
        # The sign of the step follows start and end, so only its size counts.
        ratio = abs(span / step)
        if not math.isfinite(ratio) or round(ratio + 1) < 2:
            self._refuse(
                f"Step {step:g} does not fit between start and end (span {span:g}); "
                "the previous value stays."
            )
            return
        points = round(ratio + 1)
        self._take_over({'points': points, 'step': self._step_for(span, points)})

    def when_mid_editingFinished(self):
        mid = self._typed_number(self.mid_le, "Mid", nan_allowed=True)
        if mid is None:
            return
        self._take_over({
            'mid': mid,
            'start': mid - self.info['span'] / 2,
            'end': mid + self.info['span'] / 2,
        })

    def when_span_editingFinished(self):
        span = self._typed_number(self.span_le, "Span", nan_allowed=True)
        if span is None:
            return
        self._take_over({
            'span': span,
            'start': self.info['mid'] - span / 2,
            'end': self.info['mid'] + span / 2,
            'step': self._step_for(span, self.info['points']),
        })

    def when_points_textEdited(self):
        text = self.points_le.text().strip()
        number = float(text) if is_float(text) else math.nan
        if not math.isfinite(number) or number != int(number) or number < 1:
            self._refuse("Points must be a whole number of 1 or more; the previous value stays.")
            return
        points = int(number)
        self._take_over({'points': points, 'step': self._step_for(self.info['span'], points)})

    def _show_values(self):
        for w in self.widgets:
            w.blockSignals(True)
        self.start_le.setText(str(self.info['start']))
        self.end_le.setText(str(self.info['end']))
        self.step_le.setText(str(self.info['step']))
        self.mid_le.setText(str(self.info['mid']))
        self.span_le.setText(str(self.info['span']))
        self.points_le.setText(str(self.info['points']))
        for w in self.widgets:
            w.blockSignals(False)

    def update_ui(self):
        self._show_values()
        self.info['destinations'] = np.linspace(self.info['start'], self.info['end'], self.info['points'])
        self.sig_info_changed.emit(self.info)
        # print(self.info['destinations'])


# if __name__ == "__main__":
#     app = QtWidgets.QApplication(sys.argv)
#     info = {
#         'start': 0,
#         'end': 1,
#         'step': 0.25,
#         'mid': 0.5,
#         'span': 1,
#         'points': 5,
#         'destinations': [0, 0.25, 0.5, 0.75, 1]}
#     window = LinearSetting()
#     # window.set_info(info)
#     window.show()
#     app.exec()


class ExplicitSetting(QtWidgets.QWidget):
    sig_info_changed = QtCore.pyqtSignal(object)
    # One plain sentence when the typed list cannot be used.
    sig_message = QtCore.pyqtSignal(str)

    def __init__(self, info=None):
        super(ExplicitSetting, self).__init__()
        uic.loadUi("core/ui/explicit_setting.ui", self)
        if info == None:
            self.info = copy.deepcopy(ScanInfo['levels']['level0']['setters']['setter0']['explicit_setting'])
        else:
            self.info = info
        # The entries of the unusable list that was last reported, so one bad
        # list is reported once.
        self._reported_entries = None
        self.update_ui()
        self.textEdit.textChanged.connect(self.when_explicit_input_changed)
        self.textEdit.installEventFilter(self)

    def set_info(self, info):
        self.info = info
        self.update_ui()

    def update_ui(self):
        self.textEdit.blockSignals(True)
        text = ''
        for d in self.info:
            text += f"{d}, "
        text = text[0:-2]
        self.textEdit.setText(text)
        self.textEdit.blockSignals(False)
        self._reported_entries = None

    @staticmethod
    def _entries(text):
        """The comma-separated entries of ``text`` without the blank ones."""
        return [entry.strip() for entry in text.split(',') if entry.strip()]

    @classmethod
    def _parse(cls, text):
        """The comma-separated numbers in ``text`` and None, or an empty array
        and the first entry that is not a number (blank entries are skipped)."""
        entries = cls._entries(text)
        for entry in entries:
            if not is_float(entry):
                return np.array([]), entry
        return np.array([float(entry) for entry in entries]), None

    def csv_text_to_array(self, text):
        return self._parse(text)[0]

    def when_explicit_input_changed(self):
        # Runs at every key press: the scan values follow the text at once,
        # but nothing is said while the user is still typing.
        self.info, bad_entry = self._parse(self.textEdit.toPlainText())
        if bad_entry is None:
            self._reported_entries = None
        self.sig_info_changed.emit(self.info)

    def eventFilter(self, watched, event):
        # Editing is finished when the box loses focus or Enter is pressed;
        # the key itself still reaches the box.
        if watched is self.textEdit:
            kind = event.type()
            if kind == QtCore.QEvent.Type.FocusOut:
                if event.reason() != QtCore.Qt.FocusReason.PopupFocusReason:
                    self._report_unusable_list()
            elif kind == QtCore.QEvent.Type.KeyPress:
                if (
                    event.key() in (QtCore.Qt.Key.Key_Return, QtCore.Qt.Key.Key_Enter)
                    and not event.isAutoRepeat()
                ):
                    self._report_unusable_list()
        return super().eventFilter(watched, event)

    def _report_unusable_list(self):
        """Say once, when editing is finished, that the typed list cannot be used."""
        text = self.textEdit.toPlainText()
        bad_entry = self._parse(text)[1]
        entries = self._entries(text)
        if bad_entry is None or entries == self._reported_entries:
            return
        self._reported_entries = entries
        self.sig_message.emit(
            f"'{bad_entry}' in the list of values is not a number, "
            "so this setter has no points until it is corrected."
        )


# if __name__ == "__main__":
#     app = QtWidgets.QApplication(sys.argv)
#     window = ExplicitSetting()
#     info = [1, 2, 3, 1, 2, 3, 1, 2, 3]
#     window.set_info(info)
#     window.show()
#     app.exec()


class IndividualSetter(QtWidgets.QWidget):
    sig_self_changed = QtCore.pyqtSignal(object)
    # Passes on the sentences of its linear and explicit settings.
    sig_message = QtCore.pyqtSignal(str)

    def __init__(self, info=None,setter_equipment_info=None,order=1):
        super(IndividualSetter, self).__init__()
        uic.loadUi("core/ui/individual_setter.ui", self)
        self.equipment_info=setter_equipment_info
        self.linear_setting = LinearSetting()
        self.explicit_setting = ExplicitSetting()
        self.nested_menu = NestedMenu(order=order)
        self.verticalLayout.insertWidget(0, self.nested_menu)
        self.layout().addWidget(self.linear_setting)
        self.layout().addWidget(self.explicit_setting)
        if info == None:
            self.info = copy.deepcopy(ScanInfo['levels']['level0']['setters']['setter0'])
        else:
            self.info = info
        self.update_ui()
        self.explicit_cb.stateChanged.connect(self.when_explicit_cb_state_changed)
        self.linear_setting.sig_info_changed.connect(self.when_linear_setting_changed)
        self.explicit_setting.sig_info_changed.connect(self.when_explicit_setting_changed)
        self.linear_setting.sig_message.connect(self.sig_message)
        self.explicit_setting.sig_message.connect(self.sig_message)
        self.nested_menu.sig_self_changed.connect(self.when_nested_men_changed)
        self.set_setter_equipment_info(self.equipment_info)

    def set_setter_equipment_info(self,equipment_info):
        self.nested_menu.set_choices(equipment_info)

    def set_info(self, info: dict):
        self.info = info
        self.update_ui()

    def update_ui(self):
        self.nested_menu.set_chosen_one(self.info['channel'])
        self.explicit_cb.setChecked(self.info['explicit'])
        self.explicit_setting.set_info(self.info["explicit_setting"])
        self.when_explicit_cb_state_changed(self.info['explicit'])
        self.linear_setting.set_info(self.info["linear_setting"])
        self._use_linear_destinations()

    def _use_linear_destinations(self):
        """``destinations`` are the values of the sweep in use; the data file
        names them the selected destinations."""
        if not self.info['explicit']:
            self.info['destinations'] = self.info['linear_setting']['destinations']

    def when_explicit_cb_state_changed(self, state):
        self.info['explicit'] = state
        if state:
            self.linear_setting.hide()
            self.explicit_setting.show()
            self.info['destinations'] = self.explicit_setting.info
        else:
            self.explicit_setting.hide()
            self.linear_setting.show()
            self.info['destinations'] = self.linear_setting.info['destinations']
        self.sig_self_changed.emit(self)

    def when_linear_setting_changed(self, info):
        self.info['linear_setting'] = info
        self._use_linear_destinations()
        self.sig_self_changed.emit(self)

    def when_explicit_setting_changed(self, info):
        self.info['explicit_setting'] = info
        self.info['destinations'] = self.explicit_setting.info
        self.sig_self_changed.emit(self)

    def when_nested_men_changed(self, widget):
        self.info['channel'] = widget.name
        self.sig_self_changed.emit(self)


if __name__ == "__main__":
    app = QtWidgets.QApplication(sys.argv)
    info = ScanInfo['levels']['level0']['setters']['setter1']
    window = IndividualSetter()
    window.set_info(info)
    window.show()
    app.exec()
