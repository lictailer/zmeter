"""Scan window inputs that used to raise or leave the window half-changed.

Real widgets, offscreen Qt, no device: the sweep boxes of a setter (number of
points, step, one-point sweeps), the explicit value list, and loading a JSON
file that is not a scan.
"""

import contextlib
import copy
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import numpy as np

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PyQt6 import QtCore, QtGui, QtWidgets
from PyQt6.QtTest import QTest

from core.individual_setter import ExplicitSetting, IndividualSetter, LinearSetting
from core.scan import Scan
from core.scan_info import ScanInfo
from core.scan_messages import scan_file_problem
from tests.test_scan_persistence import _PersistenceMainWindow


@contextlib.contextmanager
def slot_errors():
    """Collect errors raised inside Qt slots (PyQt hands them to sys.excepthook)."""
    errors = []
    previous = sys.excepthook
    sys.excepthook = lambda *exc_info: errors.append(exc_info[1])
    try:
        yield errors
    finally:
        sys.excepthook = previous


def _values(info):
    return {key: value for key, value in info.items() if key != "destinations"}


class LinearSettingInputTests(unittest.TestCase):
    """R176, R178 and R137: a bad number is not taken over."""

    DEFAULT = {"start": -0.5, "end": 0.5, "step": 0.01, "mid": 0, "span": 1, "points": 101}

    @classmethod
    def setUpClass(cls):
        cls.app = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])

    def setUp(self):
        self.widget = LinearSetting()
        self.addCleanup(self.widget.deleteLater)
        self.messages = []
        self.changes = []
        self.widget.sig_message.connect(self.messages.append)
        self.widget.sig_info_changed.connect(lambda info: self.changes.append(_values(info)))
        self.assertEqual(_values(self.widget.info), self.DEFAULT)

    def _type(self, box_name, text):
        """Type ``text`` into a box and leave it; fails on an error in the slot."""
        box = getattr(self.widget, box_name)
        box.setText(text)
        with slot_errors() as errors:
            box.editingFinished.emit()
        self.assertEqual(errors, [], f"{box_name}={text!r} raised inside the handler")
        return box

    def _assert_refused(self, box_name, text, shown, message_part):
        self.messages.clear()
        self.changes.clear()
        before = _values(self.widget.info)
        destinations = np.array(self.widget.info["destinations"])
        box = self._type(box_name, text)
        self.assertEqual(_values(self.widget.info), before)
        np.testing.assert_array_equal(self.widget.info["destinations"], destinations)
        self.assertEqual(box.text(), shown)
        self.assertEqual(len(self.messages), 1, self.messages)
        self.assertIn(message_part, self.messages[0])
        self.assertEqual(self.changes, [])

    def test_points_that_are_not_a_whole_number_of_one_or_more_are_refused(self):
        for text in ("2.5", "0", "-3", "abc", "", "nan", "inf", "1e400"):
            with self.subTest(text=text):
                self._assert_refused(
                    "points_le", text, "101", "Points must be a whole number of 1 or more"
                )

    def test_whole_number_points_are_taken_over_in_any_spelling(self):
        for text, points, step in (("11", 11, 0.1), ("1e2", 100, 1 / 99), ("3.0", 3, 0.5)):
            with self.subTest(text=text):
                self.messages.clear()
                box = self._type("points_le", text)
                self.assertEqual(self.widget.info["points"], points)
                self.assertIsInstance(self.widget.info["points"], int)
                self.assertAlmostEqual(self.widget.info["step"], step)
                self.assertEqual(len(self.widget.info["destinations"]), points)
                self.assertEqual(box.text(), str(points))
                self.assertEqual(self.messages, [])

    def test_step_zero_is_refused(self):
        self._assert_refused("step_le", "0", "0.01", "Step must not be 0")
        self._assert_refused("step_le", "0.0", "0.01", "Step must not be 0")

    def test_step_that_is_not_a_finite_number_is_refused(self):
        for text in ("nan", "inf", "x", ""):
            with self.subTest(text=text):
                self._assert_refused("step_le", text, "0.01", "Step must be a number")

    def test_step_larger_than_the_span_is_refused(self):
        self._assert_refused("step_le", "100", "0.01", "does not fit between start and end")

    def test_step_cannot_be_set_while_start_and_end_are_equal(self):
        self._type("end_le", "-0.5")
        self.assertEqual(self.widget.info["span"], 0)
        self._assert_refused("step_le", "0.5", "0.0", "start and end are equal")

    def test_step_too_small_to_build_a_sweep_is_refused(self):
        self._assert_refused("step_le", "1e-300", "0.01", "cannot be built")

    def test_step_keeps_the_rounding_of_before(self):
        self._type("step_le", "0.3")
        self.assertEqual(self.widget.info["points"], 4)
        self.assertAlmostEqual(self.widget.info["step"], 1 / 3)
        self.assertEqual(self.messages, [])

    def test_step_sign_follows_start_and_end(self):
        self._type("step_le", "-0.1")
        self.assertEqual(self.widget.info["points"], 11)
        self.assertAlmostEqual(self.widget.info["step"], 0.1)
        self.assertEqual(len(self.widget.info["destinations"]), 11)

        self._type("start_le", "0.5")
        self._type("end_le", "-0.5")
        self._type("step_le", "0.25")
        self.assertEqual(self.widget.info["points"], 5)
        self.assertAlmostEqual(self.widget.info["step"], -0.25)
        np.testing.assert_allclose(
            self.widget.info["destinations"], [0.5, 0.25, 0.0, -0.25, -0.5]
        )
        self.assertEqual(self.messages, [])

    def test_one_point_sweep_accepts_start_end_span_and_mid(self):
        expected = {
            "start_le": {"start": 0.3, "end": 0.5, "mid": 0.4, "span": 0.2},
            "end_le": {"start": -0.5, "end": 0.3, "mid": -0.1, "span": 0.8},
            "span_le": {"start": -0.15, "end": 0.15, "mid": 0, "span": 0.3},
            "mid_le": {"start": -0.2, "end": 0.8, "mid": 0.3, "span": 1},
        }
        for box_name, values in expected.items():
            with self.subTest(box=box_name):
                self.widget.set_info(copy.deepcopy(self.DEFAULT))
                self._type("points_le", "1")
                self.assertEqual(self.widget.info["step"], 0)
                self.messages.clear()

                self._type(box_name, "0.3")

                for key, value in values.items():
                    self.assertAlmostEqual(self.widget.info[key], value, msg=key)
                self.assertEqual(self.widget.info["points"], 1)
                self.assertEqual(self.widget.info["step"], 0)
                np.testing.assert_allclose(
                    self.widget.info["destinations"], [values["start"]]
                )
                self.assertEqual(self.widget.step_le.text(), "0")
                self.assertEqual(self.messages, [])

    def test_text_that_is_not_a_finite_number_keeps_the_previous_value(self):
        boxes = {
            "start_le": ("Start", "-0.5"),
            "end_le": ("End", "0.5"),
            "mid_le": ("Mid", "0"),
            "span_le": ("Span", "1"),
        }
        for box_name, (label, shown) in boxes.items():
            for text in ("abc", "", "1,5", "inf", "-inf", "1e999"):
                with self.subTest(box=box_name, text=text):
                    self._assert_refused(box_name, text, shown, f"{label} must be a number")

    def test_nan_is_taken_over_in_start_end_mid_and_span_as_before(self):
        # A NaN sweep tells the scan engine to leave the channel alone.
        nan = float("nan")
        cases = {
            "start_le": {"start": nan, "end": 0.5, "step": nan, "mid": nan, "span": nan},
            "end_le": {"start": -0.5, "end": nan, "step": nan, "mid": nan, "span": nan},
            "mid_le": {"start": nan, "end": nan, "step": 0.01, "mid": nan, "span": 1},
            "span_le": {"start": nan, "end": nan, "step": nan, "mid": 0, "span": nan},
        }
        for box_name, expected in cases.items():
            for text in ("nan", " NaN "):
                with self.subTest(box=box_name, text=text):
                    widget = LinearSetting()
                    self.addCleanup(widget.deleteLater)
                    messages, changes = [], []
                    widget.sig_message.connect(messages.append)
                    widget.sig_info_changed.connect(changes.append)
                    box = getattr(widget, box_name)
                    box.setText(text)
                    with slot_errors() as errors:
                        box.editingFinished.emit()

                    self.assertEqual(errors, [])
                    self.assertEqual(messages, [])
                    self.assertEqual(len(changes), 1)
                    values = _values(widget.info)
                    self.assertEqual(values.pop("points"), 101)
                    np.testing.assert_equal(values, expected)
                    self.assertEqual(box.text(), "nan")
                    # The points are what numpy makes of the sweep, as before.
                    np.testing.assert_array_equal(
                        widget.info["destinations"],
                        np.linspace(expected["start"], expected["end"], 101),
                    )
                    self.assertTrue(np.isnan(widget.info["destinations"][:-1]).all())

    def test_a_nan_sweep_can_be_typed_back_to_numbers(self):
        self._type("start_le", "nan")
        self._type("start_le", "0")
        self.assertEqual(
            _values(self.widget.info),
            {"start": 0.0, "end": 0.5, "step": 0.005, "mid": 0.25, "span": 0.5, "points": 101},
        )
        self.assertEqual(self.messages, [])

    def test_nan_is_still_refused_for_step_and_points(self):
        self._assert_refused("step_le", "nan", "0.01", "Step must be a number")
        self._assert_refused("points_le", "nan", "101", "Points must be a whole number")

    def test_valid_edits_still_recompute_the_sweep(self):
        self._type("start_le", "0")
        self.assertEqual(
            _values(self.widget.info),
            {"start": 0.0, "end": 0.5, "step": 0.005, "mid": 0.25, "span": 0.5, "points": 101},
        )
        self._type("span_le", "2")
        self.assertEqual(self.widget.info["start"], -0.75)
        self.assertEqual(self.widget.info["end"], 1.25)
        self.assertAlmostEqual(self.widget.info["step"], 0.02)
        self._type("mid_le", "1")
        self.assertEqual(self.widget.info["start"], 0.0)
        self.assertEqual(self.widget.info["end"], 2.0)
        self.assertEqual(len(self.changes), 3)
        self.assertEqual(self.messages, [])


class ExplicitSettingInputTests(unittest.TestCase):
    """R138: a typing mistake in the value list is reported, not only printed."""

    @classmethod
    def setUpClass(cls):
        cls.app = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])

    def setUp(self):
        self.widget = ExplicitSetting()
        self.addCleanup(self.widget.deleteLater)
        self.messages = []
        self.widget.sig_message.connect(self.messages.append)

    def _leave(self, reason=QtCore.Qt.FocusReason.TabFocusReason):
        """The box loses focus, as when the user clicks or tabs elsewhere."""
        QtWidgets.QApplication.sendEvent(
            self.widget.textEdit,
            QtGui.QFocusEvent(QtCore.QEvent.Type.FocusOut, reason),
        )

    def test_typing_a_list_gives_no_message(self):
        infos = []
        self.widget.sig_info_changed.connect(lambda info: infos.append(list(info)))
        self.widget.textEdit.clear()
        infos.clear()

        with slot_errors() as errors:
            QTest.keyClicks(self.widget.textEdit, "-1, -2.5e-3, -4")
            self._leave()

        self.assertEqual(errors, [])
        self.assertEqual(self.widget.textEdit.toPlainText(), "-1, -2.5e-3, -4")
        self.assertEqual(self.messages, [])
        np.testing.assert_array_equal(self.widget.info, [-1.0, -0.0025, -4.0])
        # The values follow every key press as before: a half-typed entry
        # ("-", "-2.5e", "-2.5e-") leaves the setter without points.
        typed = "-1, -2.5e-3, -4"
        self.assertEqual(
            infos,
            [
                list(ExplicitSetting._parse(typed[: count + 1])[0])
                for count in range(len(typed))
            ],
        )
        self.assertEqual(infos[0], [])
        self.assertEqual(infos[1], [-1.0])
        self.assertEqual(infos[8], [])

    def test_bad_list_is_reported_once_when_the_box_is_left(self):
        self.widget.textEdit.setPlainText("1, 2, x3")

        self.assertEqual(len(self.widget.info), 0)
        self.assertEqual(self.messages, [])

        self._leave()

        self.assertEqual(len(self.messages), 1)
        self.assertEqual(
            self.messages[0],
            "'x3' in the list of values is not a number, "
            "so this setter has no points until it is corrected.",
        )
        self.assertEqual(len(self.widget.info), 0)

        # Leaving again without a change does not repeat the sentence.
        self._leave()
        self.assertEqual(len(self.messages), 1)

        # The way back to a good list is silent.
        self.widget.textEdit.setPlainText("1, 2, 3")
        self._leave()
        np.testing.assert_array_equal(self.widget.info, [1.0, 2.0, 3.0])
        self.assertEqual(len(self.messages), 1)

        # The same mistake typed again is a new mistake.
        self.widget.textEdit.setPlainText("1, 2, x3")
        self._leave()
        self.assertEqual(len(self.messages), 2)

        # Another bad list is reported when it is finished, not before.
        self.widget.textEdit.setPlainText("1, 2, x3, y")
        self.widget.textEdit.setPlainText("1, y")
        self.assertEqual(len(self.messages), 2)
        self._leave()
        self.assertEqual(len(self.messages), 3)
        self.assertIn("'y'", self.messages[2])

    def test_bad_list_is_reported_once_when_enter_is_pressed(self):
        self.widget.textEdit.clear()
        QTest.keyClicks(self.widget.textEdit, "1; 2")
        self.assertEqual(self.messages, [])

        QTest.keyClick(self.widget.textEdit, QtCore.Qt.Key.Key_Return)

        self.assertEqual(len(self.messages), 1)
        self.assertIn("'1; 2'", self.messages[0])
        # Enter still reaches the box as before.
        self.assertEqual(self.widget.textEdit.toPlainText(), "1; 2\n")
        self.assertEqual(len(self.widget.info), 0)

        # The same list is not reported again when the box is left.
        self._leave()
        QTest.keyClick(self.widget.textEdit, QtCore.Qt.Key.Key_Enter)
        self.assertEqual(len(self.messages), 1)

    def test_enter_and_leaving_a_good_list_give_no_message(self):
        self.widget.textEdit.clear()
        QTest.keyClicks(self.widget.textEdit, "1, 2")
        QTest.keyClick(self.widget.textEdit, QtCore.Qt.Key.Key_Return)
        self._leave()

        np.testing.assert_array_equal(self.widget.info, [1.0, 2.0])
        self.assertEqual(self.messages, [])

    def test_opening_the_context_menu_is_not_the_end_of_editing(self):
        self.widget.textEdit.setPlainText("1, x")
        self._leave(QtCore.Qt.FocusReason.PopupFocusReason)
        self.assertEqual(self.messages, [])

    def test_a_list_shown_by_the_program_forgets_the_reported_one(self):
        self.widget.textEdit.setPlainText("1, x")
        self._leave()
        self.widget.set_info(np.array([1.0, 2.0]))
        self.widget.textEdit.setPlainText("1, x")
        self._leave()
        self.assertEqual(len(self.messages), 2)

    def test_valid_lists_and_blank_entries_give_no_message(self):
        for text, values in (
            ("1, 2, 3", [1.0, 2.0, 3.0]),
            ("1,,2", [1.0, 2.0]),
            ("1, 2, ", [1.0, 2.0]),
            ("", []),
        ):
            with self.subTest(text=text):
                self.widget.textEdit.setPlainText(text)
                self._leave()
                np.testing.assert_array_equal(self.widget.info, values)
        self.assertEqual(self.messages, [])

    def test_setter_passes_the_sentences_of_both_editors_on(self):
        setter = IndividualSetter()
        self.addCleanup(setter.deleteLater)
        messages = []
        setter.sig_message.connect(messages.append)

        setter.linear_setting.points_le.setText("2.5")
        setter.linear_setting.points_le.editingFinished.emit()
        setter.explicit_setting.textEdit.setPlainText("1; 2")
        self.assertEqual(len(messages), 1)
        QTest.keyClick(setter.explicit_setting.textEdit, QtCore.Qt.Key.Key_Return)

        self.assertEqual(len(messages), 2)
        self.assertIn("Points must be a whole number", messages[0])
        self.assertIn("'1; 2'", messages[1])

    def test_the_destinations_of_a_setter_are_those_of_the_sweep_in_use(self):
        info = copy.deepcopy(ScanInfo["levels"]["level0"]["setters"]["setter0"])
        info["linear_setting"].update(start=-2.0, end=2.0, mid=0.0, span=4.0, step=1.0, points=5)
        setter = IndividualSetter(info, {"nidaq_0": ["AO0"]})
        self.addCleanup(setter.deleteLater)
        np.testing.assert_allclose(setter.info["destinations"], [-2, -1, 0, 1, 2])
        setter.linear_setting.end_le.setText("6")
        setter.linear_setting.end_le.editingFinished.emit()
        np.testing.assert_allclose(setter.info["destinations"], [-2, 0, 2, 4, 6])
        setter.explicit_cb.setChecked(True)
        np.testing.assert_allclose(setter.info["destinations"], setter.explicit_setting.info)


SETTERS = {"nidaq_0": ["AO0", "AO1"]}
GETTERS = {"nidaq_0": ["AI0", "AI1"]}


def _json_ready(value):
    return json.loads(json.dumps(value, default=list))


class LoadNotAScanTests(unittest.TestCase):
    """R169: a JSON object that is not a scan is refused before anything changes."""

    @classmethod
    def setUpClass(cls):
        cls.app = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])

    def setUp(self):
        self.temp_directory = tempfile.TemporaryDirectory(prefix="zmeter_load_")
        self.addCleanup(self.temp_directory.cleanup)
        self.output_root = Path(self.temp_directory.name)
        self.main_window = _PersistenceMainWindow(self.output_root)
        info = copy.deepcopy(ScanInfo)
        info["plots"] = {"line_plots": {"0": {"x": "level0", "y": "L0G0_nidaq_0_AI0"}}, "image_plots": {}}
        self.scan = Scan(
            name="keep_me",
            info=info,
            setter_equipment_info=SETTERS,
            getter_equipment_info=GETTERS,
            main_window=self.main_window,
        )
        self.addCleanup(self._cleanup_widgets)

    def _cleanup_widgets(self):
        self.scan.close()
        self.scan.deleteLater()
        self.main_window.close()
        self.main_window.deleteLater()
        self.app.processEvents()

    def _write(self, name, payload):
        path = self.output_root / name
        path.write_text(json.dumps(payload), encoding="utf-8")
        return path

    def _load(self, path):
        with mock.patch(
            "core.scan.QFileDialog.getOpenFileName", return_value=(str(path), "")
        ), slot_errors() as errors:
            self.scan.load_button.click()
        self.assertEqual(errors, [], f"loading {path.name} raised inside the handler")

    def _window_state(self):
        objects = (
            self.scan.info,
            self.scan.all_level_setting,
            self.scan.all_plot_setting,
            self.scan.scrollArea.widget(),
            *self.scan.graphing_plots,
        )
        values = (
            self.scan.lineEdit.text(),
            json.dumps(self.scan.info["levels"], default=list),
            json.dumps(self.scan.info["plots"]),
        )
        return objects, values

    def _assert_same_window(self, before):
        objects, values = self._window_state()
        self.assertEqual(len(objects), len(before[0]))
        for old, new in zip(before[0], objects):
            self.assertIs(new, old)
        self.assertEqual(values, before[1])
        self.assertEqual(len(self.scan.graphing_plots), 3)
        self.assertIs(self.scan.scrollArea.widget(), self.scan.all_level_setting)

    def test_files_that_are_not_scans_are_refused_before_anything_changes(self):
        levels = _json_ready(ScanInfo["levels"])
        plots = {"line_plots": {}, "image_plots": {}}
        broken_level = copy.deepcopy(levels)
        del broken_level["level1"]["setters"]
        broken_setter = copy.deepcopy(levels)
        del broken_setter["level0"]["setters"]["setter0"]["linear_setting"]["points"]
        cases = {
            "queue.json": (
                {"format_version": 1, "items": [{"scan": "01_a.json"}]},
                "it is a queue file, not a scan",
            ),
            "0001_a.setup.json": (
                {"format_version": 1, "scan_file": "0001_a.json", "questionnaire": None, "setup": {}},
                "it holds questionnaire answers, not a scan",
            ),
            "empty.json": ({}, "it is not a scan file (it has no levels)"),
            "levels_list.json": (
                {"name": "x", "levels": [1, 2], "plots": plots},
                "it is not a scan file (it has no levels)",
            ),
            "no_name.json": ({"levels": levels, "plots": plots}, "it has no scan name"),
            "number_name.json": (
                {"name": 5, "levels": levels, "plots": plots},
                "its scan name is not text",
            ),
            "no_plots.json": ({"name": "x", "levels": levels}, "it has no plot settings"),
            "plots_list.json": (
                {"name": "x", "levels": levels, "plots": [1]},
                "it has no plot settings",
            ),
            "broken_level.json": (
                {"name": "x", "levels": broken_level, "plots": plots},
                "its level1 has no usable 'setters' entry",
            ),
            "broken_setter.json": (
                {"name": "x", "levels": broken_setter, "plots": plots},
                "setter0 of its level0 is incomplete",
            ),
        }
        for name, (payload, reason) in cases.items():
            with self.subTest(name=name):
                before = self._window_state()
                log_before = len(self.scan._display_log_history)

                self._load(self._write(name, payload))

                self._assert_same_window(before)
                self.assertEqual(
                    self.scan.message_line.message(),
                    f"Cannot load '{name}': {reason}. Nothing in this window was changed.",
                )
                self.assertEqual(len(self.scan._display_log_history), log_before + 1)
                self.assertIn(f"Cannot load '{name}'", self.scan._display_log_history[-1])
                self.assertIn("[ERROR]", self.scan._display_log_history[-1])
                self.assertEqual(self.scan.info["scan_log"], [])

    def test_unreadable_files_name_the_file_and_the_reason(self):
        not_json = self.output_root / "notes.json"
        not_json.write_text("not json at all", encoding="utf-8")
        newer = self._write(
            "newer.json", {"format_version": 99, "name": "x", "levels": {}, "plots": {}}
        )
        cases = (
            (not_json, "Cannot load 'notes.json': it is not a readable JSON file."),
            (self._write("list.json", [1, 2]), "Cannot load 'list.json': Loaded file did not contain a scan dictionary."),
            (self.output_root / "missing.json", "Cannot load 'missing.json': the file could not be opened"),
            (newer, "Cannot load 'newer.json': This file uses scan format_version 99"),
        )
        for path, expected in cases:
            with self.subTest(name=path.name):
                before = self._window_state()
                self._load(path)
                self._assert_same_window(before)
                self.assertTrue(
                    self.scan.message_line.message().startswith(expected),
                    self.scan.message_line.message(),
                )
                self.assertIn("Load failed:", self.scan._display_log_history[-1])

    def test_a_scan_setting_still_loads_and_says_so(self):
        info = _json_ready(ScanInfo)
        info["name"] = "gate_sweep"
        info["data"] = {}
        info["plots"] = {"line_plots": {}, "image_plots": {}}
        self.assertIsNone(scan_file_problem(info))
        before = self._window_state()

        self._load(self._write("scan_setting_gate.json", info))

        self.assertIsNot(self.scan.all_level_setting, before[0][1])
        self.assertEqual(self.scan.lineEdit.text(), "gate_sweep")
        self.assertEqual(
            self.scan.message_line.message(), "Loaded scan_setting_gate.json."
        )

    def test_a_scan_file_with_a_null_name_loads_with_an_empty_name(self):
        # Such a file loaded before the check existed; it still does.
        info = _json_ready(ScanInfo)
        info["name"] = None
        info["data"] = {}
        info["plots"] = {"line_plots": {}, "image_plots": {}}
        self.assertIsNone(scan_file_problem(info))
        before = self._window_state()

        self._load(self._write("null_name.json", info))

        self.assertIsNot(self.scan.all_level_setting, before[0][1])
        self.assertFalse(self.scan.info["name"])
        self.assertEqual(self.scan.lineEdit.text(), "")
        self.assertEqual(self.scan.windowTitle(), "")
        self.assertEqual(self.scan.message_line.message(), "Loaded null_name.json.")

    def test_unresolved_channels_are_named_on_the_message_line(self):
        info = _json_ready(ScanInfo)
        info["name"] = "other_setup"
        info["plots"] = {"line_plots": {}, "image_plots": {}}
        info["levels"]["level0"]["setters"]["setter0"]["channel"] = "SR860_0_X"

        self._load(self._write("other.json", info))

        message = self.scan.message_line.message()
        self.assertEqual(
            message,
            "Loaded other.json, but it uses 1 channel not available on this setup "
            "(marked 'unresolved'). Choose other channels before scanning.",
        )
        self.assertIn("1 unresolved channel in other.json:", "\n".join(self.scan._display_log_history))

    def test_an_error_inside_the_load_is_reported_instead_of_escaping(self):
        info = _json_ready(ScanInfo)
        info["name"] = "x"
        info["plots"] = {"line_plots": {}, "image_plots": {}}
        path = self._write("valid.json", info)

        with mock.patch.object(self.scan, "load_info", side_effect=RuntimeError("boom")):
            self._load(path)

        self.assertIn("'valid.json' could not be loaded completely: boom", self.scan.message_line.message())
        self.assertIn("Load failed: RuntimeError: boom", self.scan._display_log_history[-1])


if __name__ == "__main__":
    unittest.main()
