"""The scan window's message line: one plain sentence for every refusal.

Offscreen Qt with a probe scan engine and a fake main window; no device.
"""

import copy
import os
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import numpy as np
from PyQt6 import QtCore, QtWidgets
from PyQt6.QtTest import QTest

from core.all_level import AllLevelSetting
from core.array_levels import FIXED_AXIS_KEY
from core.scan import Scan, _BoundaryOutcome, _OutputJobResult
from core.scan_info import ScanInfo
from core.scan_messages import (
    MessageLine,
    devices_not_restored_notice,
    finish_notice,
    load_failure_notice,
    output_problem_notices,
    scan_error_notice,
    start_failure_notice,
)
from tests.test_scan_boundaries import _BoundaryMainWindow, _ProbeLogic


PROGRAMMER_WORDS = (
    "catalog", "mutation", "quiesce", "thread", "snapshot", "finalizer",
    "finaliz", "runtime", "session", "sealed", "Error:", "Exception",
)


class MessageLineWidgetTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])

    def setUp(self):
        self.line = MessageLine()
        self.addCleanup(self.line.deleteLater)
        self.line.resize(300, self.line.height())

    def test_short_message_is_shown_whole_with_its_tooltip(self):
        self.line.show_message("Step must not be 0.")

        self.assertEqual(self.line.text(), "Step must not be 0.")
        self.assertEqual(self.line.message(), "Step must not be 0.")
        self.assertEqual(self.line.toolTip(), "Step must not be 0.")

    def test_long_message_is_cut_on_one_line_and_kept_in_the_tooltip(self):
        long_text = "Cannot load this file because " + "it is very long " * 60
        one_line_height = self.line.height()

        self.line.show_message(long_text, "ERROR")

        self.assertLess(len(self.line.text()), len(long_text))
        self.assertTrue(self.line.text().endswith("\u2026"))
        self.assertLessEqual(
            self.line.fontMetrics().horizontalAdvance(self.line.text()), 300
        )
        self.assertEqual(self.line.toolTip(), " ".join(long_text.split()))
        self.assertEqual(self.line.height(), one_line_height)
        self.assertEqual(self.line.maximumHeight(), self.line.minimumHeight())
        self.assertLessEqual(one_line_height, self.line.fontMetrics().height() + 6)

        # A wider window shows more of the text again.
        self.line.show()
        self.line.resize(600, one_line_height)
        self.app.processEvents()
        self.assertGreater(
            self.line.fontMetrics().horizontalAdvance(self.line.text()), 300
        )
        self.assertTrue(self.line.text().endswith("\u2026"))
        self.assertEqual(self.line.height(), one_line_height)

    def test_line_breaks_become_spaces_and_clear_empties_the_line(self):
        self.line.show_message("first\nsecond\n  third", "WARNING")
        self.assertEqual(self.line.message(), "first second third")
        self.assertIn("color", self.line.styleSheet())

        self.line.clear_message()
        self.assertEqual(self.line.text(), "")
        self.assertEqual(self.line.toolTip(), "")
        self.assertEqual(self.line.styleSheet(), "")


class NoticeTextTests(unittest.TestCase):
    """The pure wording helpers."""

    def test_engine_errors_name_the_action_the_channel_and_the_reason(self):
        cases = {
            "RuntimeError: operation=write; level=0; target_index=3; indices=[3, 0]; "
            "channel=nidaq_0_AO0; value=0.25; cause=KeyError: \"No equipment found that "
            "matches channel 'nidaq_0_AO0'.\"":
                "The scan stopped: writing nidaq_0_AO0 failed (No equipment found that "
                "matches channel 'nidaq_0_AO0').",
            "RuntimeError: operation=read; level=1; target_index=0; indices=[0, 2]; "
            "channel=SR860_0_X; cause=TimeoutError: no answer after 5 s":
                "The scan stopped: reading SR860_0_X failed (no answer after 5 s).",
            "RuntimeError: operation=array_read; level=0; indices=[]; channel=andor_0_image; "
            "cause=ArrayShapeError: andor_0_image: array read has shape (4,), expected (8,)":
                "The scan stopped: reading andor_0_image failed (andor_0_image: array read "
                "has shape (4,), expected (8,)).",
            "RuntimeError: operation=manual_before; level=1; indices=[0, 0]; "
            "channel=keithley_0_voltage; value=1.0; cause=ValueError: outside device limit":
                "The scan stopped: the manual set of keithley_0_voltage before the level "
                "failed (outside device limit).",
            "ZeroDivisionError: division by zero":
                "The scan stopped with an error: division by zero.",
        }
        for error_text, expected in cases.items():
            with self.subTest(error=error_text[:40]):
                self.assertEqual(scan_error_notice(error_text), expected)

    def test_start_and_restore_failures_name_the_device(self):
        failure = SimpleNamespace(
            device_id="lockin_1", action="stop_scan", error_type="RuntimeError",
            message="monitor still active.",
        )
        error = RuntimeError("stop_for_scan failed: device 'lockin_1' stop_scan failed")
        error.report = SimpleNamespace(failures=(failure,))

        self.assertEqual(
            start_failure_notice(error),
            "The scan did not start: device 'lockin_1' (monitor still active) could not "
            "be switched to scan mode. Nothing was measured or saved. Check the device "
            "panel, then start again.",
        )
        self.assertEqual(
            devices_not_restored_notice(error),
            "Device 'lockin_1' (monitor still active) could not be switched back from "
            "scan mode. Check the device panel.",
        )
        self.assertEqual(
            start_failure_notice(ValueError("Fixed level2 cannot record getters.")),
            "The scan did not start: Fixed level2 cannot record getters. "
            "Nothing was measured or saved.",
        )
        self.assertEqual(
            devices_not_restored_notice(RuntimeError("no answer")),
            "The devices of the scan could not be switched back from scan mode: "
            "no answer. Check their panels.",
        )

    def test_load_failures_name_the_file(self):
        self.assertEqual(
            load_failure_notice("C:/data/a.json", FileNotFoundError(2, "No such file")),
            "Cannot load 'a.json': the file could not be opened ([Errno 2] No such file).",
        )
        self.assertEqual(
            load_failure_notice("a.json", ValueError("Invalid scan format_version: 'x'")),
            "Cannot load 'a.json': Invalid scan format_version: 'x'.",
        )

    def test_finish_notice_says_how_the_run_ended_and_where_the_data_is(self):
        saved = (("INFO", "PPT save succeeded: log.pptx (2 slide(s))"),
                 ("INFO", "PPT backup succeeded: Z:/b/log.pptx"),
                 ("INFO", "Manual save succeeded: D:/data/0007_map.json"),
                 ("INFO", "JSON backup succeeded: Z:/b/0007_map.json"))
        self.assertEqual(
            finish_notice("completed", None, "D:/data/0007_map.json", saved),
            "Scan finished. Data saved as 0007_map.json.",
        )
        no_drive = (("INFO", "PPT save succeeded: log.pptx (2 slide(s))"),
                    ("WARNING", "PPT backup skipped: drive Z: not found."),
                    ("INFO", "Manual save succeeded: /data/0007_map.json"),
                    ("WARNING", "JSON backup skipped: drive Z: not found."))
        self.assertEqual(
            finish_notice("stopped by user", None, "/data/0007_map.json", no_drive),
            "Scan stopped. Data saved as 0007_map.json. "
            "No backup copy was made: drive Z: was not found.",
        )
        recovery = (("ERROR", "PPT save failed: OSError: PowerPoint is missing"),
                    ("WARNING", "Manual save canceled by user; writing recovery JSON."),
                    ("WARNING", "Recovery JSON saved: /app/recovery/recovery_1_map.json"))
        self.assertEqual(
            finish_notice("stopped for restart", None, None, recovery),
            "Scan stopped to start again. Data saved only as a recovery file: "
            "/app/recovery/recovery_1_map.json. The PPT slides could not be added.",
        )
        lost = (("ERROR", "Manual save failed: OSError: disk full"),
                ("ERROR", "Recovery JSON save failed: OSError: disk full"))
        self.assertEqual(
            finish_notice("error", "The scan stopped: reading x failed (no answer).", None, lost),
            "The scan stopped: reading x failed (no answer). "
            "The data was NOT saved; see the log on the settings tab.",
        )
        self.assertEqual(
            output_problem_notices(
                (("WARNING", "JSON backup skipped: backup path is empty."),
                 ("WARNING", "PPT backup failed: OSError: x"),
                 ("ERROR", "Something new went wrong"))
            ),
            ["No backup copy was made: the backup path is empty.",
             "The backup copy could not be written.",
             "See the log on the settings tab for a problem while saving."],
        )


class ScanWindowMessageTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])

    def setUp(self):
        self.temp_directory = tempfile.TemporaryDirectory(prefix="zmeter_messages_")
        self.addCleanup(self.temp_directory.cleanup)
        self.output_root = Path(self.temp_directory.name)
        self.main_window = _BoundaryMainWindow(self.output_root)
        info = copy.deepcopy(ScanInfo)
        info["plots"] = {"line_plots": {}, "image_plots": {}}
        self.scan = Scan(
            name="messages",
            info=info,
            setter_equipment_info={},
            getter_equipment_info={},
            main_window=self.main_window,
        )
        self.engine = self.scan.logic
        self.logic = _ProbeLogic()
        self.scan.logic = self.logic
        self.scan._capture_participating_device_ids = lambda: ()
        self.addCleanup(self._cleanup)

    def _cleanup(self):
        self._wait_until(lambda: self.scan._boundary_thread is None, fail=False)
        if self.scan._runtime_activity_reservation is not None:
            self.scan._release_runtime_activity_reservation()
        self.scan.close()
        self.main_window.close()
        self.scan.deleteLater()
        self.main_window.deleteLater()
        self.app.processEvents()

    def _wait_until(self, predicate, *, timeout=2.0, fail=True):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            self.app.processEvents(QtCore.QEventLoop.ProcessEventsFlag.AllEvents, 20)
            if predicate():
                return True
            time.sleep(0.002)
        if fail:
            self.fail("timed out waiting for the scan window")
        return False

    def _line(self):
        return self.scan.message_line.message()

    def _log(self):
        return "\n".join(self.scan._display_log_history)

    def _assert_plain(self, message):
        self.assertTrue(message)
        self.assertTrue(message.endswith("."), message)
        for word in PROGRAMMER_WORDS:
            self.assertNotIn(word.lower(), message.lower())

    def _level(self, index=0):
        return self.scan.all_level_setting.verticalLayout.itemAt(index).widget()

    # ------------------------------------------------------------ the line --

    def test_message_line_is_outside_the_tabs_and_visible_on_every_tab(self):
        line = self.scan.message_line
        self.assertIs(line.parentWidget(), self.scan)
        self.assertEqual(self.scan.verticalLayout.indexOf(line), self.scan.verticalLayout.count() - 1)
        self.scan.resize(900, 700)
        self.scan.show()
        self.app.processEvents()
        self.assertGreaterEqual(self.scan.ScanTab.count(), 5)
        for index in range(self.scan.ScanTab.count()):
            self.scan.ScanTab.setCurrentIndex(index)
            self.app.processEvents()
            self.assertTrue(line.isVisible(), self.scan.ScanTab.tabText(index))
            self.assertGreater(line.geometry().top(), self.scan.ScanTab.geometry().bottom() - 1)
        self.assertLessEqual(line.height(), line.fontMetrics().height() + 6)

        # Large screen fonts can make the window wider than 900 from the start.
        width = self.scan.width()
        self.scan._show_message("x " * 2000, "ERROR")
        self.app.processEvents()
        self.assertEqual(self.scan.width(), width)
        self.assertTrue(line.text().endswith("\u2026"))

    def test_log_only_messages_keep_their_log_line_and_new_ones_are_not_saved(self):
        self.scan.when_stop_clicked()

        self.assertIn("nothing to stop", self._log())
        self.assertEqual(self.scan.info["scan_log"], [])
        self.assertEqual(self.scan._current_scan_log, [])

    # -------------------------------------------------- buttons with no scan --

    def test_stop_pause_and_resume_without_a_scan_say_so(self):
        cases = (
            (self.scan.stop_button, "No scan is running in this window, so there is nothing to stop."),
            (self.scan.stop_button_2, "No scan is running in this window, so there is nothing to stop."),
            (self.scan.pause_button_1, "No scan is running in this window, so there is nothing to pause."),
            (self.scan.resume_button_3, "No scan is running in this window, so there is nothing to resume."),
        )
        for button, expected in cases:
            with self.subTest(button=button.objectName()):
                self.scan.message_line.clear_message()
                button.click()
                self.assertEqual(self._line(), expected)
                self._assert_plain(self._line())
        self.assertEqual(self.scan.scan_state, "idle")
        self.assertFalse(self.logic.started)

    def test_stop_while_the_last_run_is_being_saved(self):
        self.scan._set_scan_state("finalizing")
        self.scan.when_stop_clicked()
        self.assertEqual(
            self._line(),
            "The scan has already ended and is being saved; there is nothing to stop.",
        )

        self.scan.when_scan_clicked()
        self.assertTrue(self.scan._start_new_scan_after_stop)
        self.assertIn("starts again by itself", self._line())
        self.assertIn("Scan restart queued until finalization completes.", self._log())

        self.scan.when_stop_clicked()
        self.assertFalse(self.scan._start_new_scan_after_stop)
        self.assertEqual(
            self._line(), "The scan will not start again: the waiting restart is cancelled."
        )
        self.scan._set_scan_state("idle")

    # ------------------------------------------------------------ starting --

    def test_scan_click_while_the_window_is_closed_for_new_work(self):
        self.scan._shutdown_requested = True

        self.assertFalse(self.scan.when_scan_clicked())
        self.assertEqual(
            self._line(), "Not started: ZMeter is closing."
        )
        self.scan.message_line.clear_message()
        self.assertFalse(self.scan.start_scan())
        self.assertIn("Not started", self._line())
        self.assertEqual(self.main_window.reservations, [])

    def test_second_scan_click_during_preparation_is_refused_with_a_sentence(self):
        release = []
        self.main_window.stop_callback = lambda _ids: self._hold(release)
        self.scan._show_message("an older notice")

        self.assertTrue(self.scan.when_scan_clicked())
        self.assertEqual(self.scan.scan_state, "preparing")
        self.assertEqual(self._line(), "")

        self.assertFalse(self.scan.when_scan_clicked())
        self.assertEqual(
            self._line(),
            "The scan is already starting; this click was ignored. "
            "Wait, or click Stop to cancel the start.",
        )
        self.assertIn("Scan start ignored: device preparation is still running.", self._log())

        self.scan.when_stop_clicked()
        self.assertEqual(
            self._line(), "Cancelling the scan start; nothing will be measured or saved."
        )
        release.append(True)
        self._wait_until(lambda: self.scan.scan_state == "idle" and self.scan.outputs_finalized)
        self.assertFalse(self.logic.started)
        self.assertEqual(self._line(), "Scan start cancelled. Nothing was measured or saved.")
        self.assertIn(
            "Scan error: Scan start failed: RuntimeError: scan start canceled before execution",
            self._log(),
        )

    @staticmethod
    def _hold(release):
        deadline = time.monotonic() + 2.0
        while not release and time.monotonic() < deadline:
            time.sleep(0.005)

    def test_preparation_failure_is_one_plain_sentence_and_keeps_its_log_line(self):
        def fail(_ids):
            raise RuntimeError("lock-in is busy")

        self.main_window.stop_callback = fail

        self.scan.scan_button_1.click()
        self._wait_until(lambda: self.scan.scan_state == "idle" and self.scan.outputs_finalized)

        self.assertEqual(
            self._line(),
            "The scan did not start: lock-in is busy. Nothing was measured or saved.",
        )
        self.assertIn(
            "Scan error: Scan preparation failed: RuntimeError: lock-in is busy", self._log()
        )
        self.assertTrue(self.scan.load_button.isEnabled())

    def test_start_refused_by_the_device_manager_is_shown_after_a_button_click(self):
        refusal = RuntimeError("devices are being disconnected")
        self.main_window.reserve_runtime_activity = mock.Mock(side_effect=refusal)

        with self.assertRaises(RuntimeError):
            self.scan.when_scan_clicked()
        self.assertEqual(self.scan.scan_state, "idle")

        self.scan.scan_button.click()

        self.assertEqual(
            self._line(),
            "The scan did not start: devices are being disconnected. "
            "Nothing was measured or saved.",
        )
        self.assertIn(
            "Scan start failed: RuntimeError: devices are being disconnected", self._log()
        )
        self.assertEqual(self.scan.scan_state, "idle")
        self.assertEqual(self.scan.info["scan_log"], [])

    def test_channels_without_a_scan_range_are_named_at_start(self):
        self.main_window.channel_service = SimpleNamespace(
            channels_without_scan_limit=lambda channels: [
                channel for channel in channels if channel == "nidaq_0_AO1"
            ]
        )

        self.assertTrue(self.scan.when_scan_clicked())
        self._wait_until(lambda: self.logic.started)

        self.assertEqual(
            self._line(),
            "No scan range is set for nidaq_0_AO1, so the values written there are not "
            "range-checked. Set one in the Scan Range window if a limit is needed.",
        )
        self.assertIn("[ScanRange] No scan limit for nidaq_0_AO1;", self._log())

    # ------------------------------------------------------- during a scan --

    def _running(self):
        self.logic.started = True
        self.scan._set_scan_state("running")
        self.scan._request_logic_stop = mock.Mock()
        self.addCleanup(self.scan._set_scan_state, "idle")

    def test_stop_pause_resume_and_scan_during_a_run_say_what_happens(self):
        self._running()

        self.scan.pause_button_1.click()
        self.assertEqual(
            self._line(),
            "Pausing after the current step. The settings stay locked; "
            "click Resume to go on or Stop to end the scan.",
        )
        self.scan.resume_button_1.click()
        self.assertEqual(self._line(), "The scan goes on.")

        self.scan.scan_button_1.click()
        self.assertEqual(
            self._line(),
            "Scan clicked during a run: this run stops after the current step and is "
            "saved, then the scan starts again. Click Stop to cancel the restart.",
        )
        self.assertTrue(self.scan._start_new_scan_after_stop)
        self.assertIn("Scan button clicked during active run", self._log())

        self.scan.stop_button_1.click()
        self.assertEqual(
            self._line(), "Stopping after the current step; the data so far will be saved."
        )
        self.assertFalse(self.scan._start_new_scan_after_stop)
        self.assertEqual(self.scan._request_logic_stop.call_count, 2)
        for line in ("Pause requested.", "Resume requested."):
            self.assertIn(line, self._log())

    def test_scan_click_during_a_run_with_a_failing_device_stop_is_reported(self):
        self._running()
        self.scan._request_logic_stop.side_effect = RuntimeError("magnet did not answer")

        self.scan.scan_button_2.click()

        self.assertEqual(
            self._line(),
            "The run is stopping and will be saved, but a device reported a problem "
            "when it was told to stop: magnet did not answer. The scan will not start "
            "again by itself.",
        )
        self.assertFalse(self.scan._start_new_scan_after_stop)
        self.assertIn(
            "Stop before restart failed: RuntimeError: magnet did not answer", self._log()
        )

    def test_update_plots_during_a_run_says_what_is_no_longer_drawn(self):
        self._running()
        self.scan.update_plots_button_1.click()
        self.assertIn("points measured before this click are not drawn again", self._line())

    def test_engine_error_is_shown_as_a_plain_sentence(self):
        error = (
            "RuntimeError: operation=write; level=0; target_index=0; indices=[0, 0]; "
            "channel=nidaq_0_AO0; value=-0.5; cause=KeyError: \"No equipment found that "
            "matches channel 'nidaq_0_AO0'.\""
        )
        # The scan engine reports its error through this signal.
        self.engine.sig_scan_error.emit(error)

        self.assertEqual(
            self._line(),
            "The scan stopped: writing nidaq_0_AO0 failed (No equipment found that "
            "matches channel 'nidaq_0_AO0').",
        )
        self.assertIn(f"Scan error: {error}", self._log())
        self.assertEqual(self.scan._run_error_message, error)

    # ------------------------------------------------------------ scan end --

    def _finish(self, result):
        self.scan._finalize_outputs_scheduled = True
        self.scan._set_scan_state("finalizing")
        self.scan._complete_scan_finalization(_BoundaryOutcome(value=result), object())
        self.assertEqual(self.scan.scan_state, "idle")

    def test_finished_scan_names_the_saved_file(self):
        path = str(self.output_root / "0000_messages.json")
        self._finish(
            _OutputJobResult(
                (("INFO", f"Manual save succeeded: {path}"),
                 ("WARNING", "JSON backup skipped: drive Z: not found.")),
                (),
                json_path=path,
            )
        )

        self.assertEqual(
            self._line(),
            "Scan finished. Data saved as 0000_messages.json. "
            "No backup copy was made: drive Z: was not found.",
        )
        self.assertIn("JSON backup skipped: drive Z: not found.", self._log())

    def test_last_run_error_notice_is_the_error_sentence_of_the_last_run(self):
        self.assertIsNone(self.scan.last_run_error_notice)

        self.scan.handle_scan_error(
            "RuntimeError: operation=read; level=0; indices=[4]; channel=SR860_0_X; "
            "cause=TimeoutError: no answer"
        )

        self.assertEqual(
            self.scan.last_run_error_notice,
            "The scan stopped: reading SR860_0_X failed (no answer).",
        )
        self.assertEqual(self.scan.last_run_error_notice, self._line())
        with self.assertRaises(AttributeError):
            self.scan.last_run_error_notice = "changed"

        # The next run starts without an error.
        self.scan._start_new_scan_log_session()
        self.assertIsNone(self.scan.last_run_error_notice)

    def test_scan_stopped_by_an_error_keeps_the_error_in_the_finish_line(self):
        path = str(self.output_root / "0000_messages.json")
        self.scan.handle_scan_error(
            "RuntimeError: operation=read; level=0; indices=[4]; channel=SR860_0_X; "
            "cause=TimeoutError: no answer"
        )
        self._finish(
            _OutputJobResult(
                (("INFO", f"Manual save succeeded: {path}"),),
                (),
                restore_error=RuntimeError("panel did not restart"),
                json_path=path,
            )
        )

        self.assertEqual(
            self._line(),
            "The scan stopped: reading SR860_0_X failed (no answer). "
            "The devices of the scan could not be switched back from scan mode: "
            "panel did not restart. Check their panels. Data saved as 0000_messages.json.",
        )

    # ------------------------------------------------------- level editor --

    def test_level_editor_refusals_reach_the_message_line(self):
        level = self._level()

        level.master_delete_one_pb.click()
        self.assertEqual(len(level.individual_level_info["setters"]), 1)
        self.assertIn("A level keeps at least one master.", self._line())

        level.manual_set_before_add_pb.click()
        self.assertEqual(level.individual_level_info["manual_set_before"], [])
        self.assertEqual(self._line(), "Choose a channel for the manual set first, then add it.")

        level.manual_set_after_remove_last_pb.click()
        self.assertEqual(
            self._line(), "The 'manual set after' list is already empty; nothing was removed."
        )

        setter = level.verticalLayout.itemAt(0).widget()
        setter.linear_setting.points_le.setText("2.5")
        setter.linear_setting.points_le.editingFinished.emit()
        self.assertEqual(
            self._line(), "Points must be a whole number of 1 or more; the previous value stays."
        )
        self.assertEqual(
            self.scan.info["levels"]["level0"]["setters"]["setter0"]["linear_setting"]["points"],
            101,
        )
        self.assertIn("Points must be a whole number", self._log())

    def test_typing_a_value_list_says_nothing_until_it_is_finished(self):
        setter = self._level(0).verticalLayout.itemAt(0).widget()
        setter.explicit_cb.setChecked(True)
        box = setter.explicit_setting.textEdit
        box.clear()
        self.scan.message_line.clear_message()
        log_lines = len(self.scan._display_log_history)

        QTest.keyClicks(box, "-1, -2.5e-3, -4")
        QTest.keyClick(box, QtCore.Qt.Key.Key_Return)

        self.assertEqual(self._line(), "")
        self.assertEqual(len(self.scan._display_log_history), log_lines)
        np.testing.assert_array_equal(
            self.scan.info["levels"]["level0"]["setters"]["setter0"]["destinations"],
            [-1.0, -0.0025, -4.0],
        )

        QTest.keyClicks(box, ", 5x")
        self.assertEqual(self._line(), "")
        QTest.keyClick(box, QtCore.Qt.Key.Key_Return)

        self.assertEqual(
            self._line(),
            "'5x' in the list of values is not a number, "
            "so this setter has no points until it is corrected.",
        )
        self.assertEqual(len(self.scan._display_log_history), log_lines + 1)

    def test_sentences_still_arrive_after_levels_are_added_and_rebuilt(self):
        self.scan.all_level_setting.add_pb.click()
        new_level = self._level(2)
        new_level.master_delete_one_pb.click()
        self.assertIn("A level keeps at least one master.", self._line())

        self.scan.message_line.clear_message()
        new_level.master_add_one_pb.click()
        added = new_level.verticalLayout.itemAt(1).widget()
        added.linear_setting.step_le.setText("0")
        added.linear_setting.step_le.editingFinished.emit()
        self.assertEqual(self._line(), "Step must not be 0; the previous value stays.")

        for _ in range(3):
            self.scan.all_level_setting.delete_pb.click()
        self.assertEqual(self.scan.all_level_setting.verticalLayout.count(), 0)
        self.scan.all_level_setting.delete_pb.click()
        self.assertEqual(self._line(), "There is no level to delete.")

    def test_plot_editor_refusals_reach_the_message_line(self):
        self.scan.all_plot_setting.pushButton_delete_line.click()
        self.assertEqual(self._line(), "There is no line plot to delete.")
        self.scan.all_plot_setting.pushButton_delete_image.click()
        self.assertEqual(self._line(), "There is no image plot to delete.")

    def test_plots_that_do_not_fit_on_the_three_tabs_are_counted(self):
        self.scan.PlotsPerPage.setCurrentText("2x1")
        for _ in range(7):
            self.scan.all_plot_setting.pushButton_add_line.click()

        self.assertEqual(
            self._line(),
            "Only the first 6 of 7 plots are shown (3 tabs of 2x1). "
            "Choose more plots per page to see the others.",
        )
        self.scan.PlotsPerPage.setCurrentText("2x2")
        self.scan.message_line.clear_message()
        self.scan.update_plots_button_1.click()
        self.assertEqual(self._line(), "")

    # ------------------------------------------------------------ tooltips --

    def _locked_controls(self):
        return (
            self.scan.PlotsPerPage,
            self.scan.all_level_setting,
            self.scan.all_plot_setting,
            self.scan.load_button,
            self.scan.save_setting_button,
        )

    def test_controls_locked_by_a_scan_say_why_and_get_their_tooltip_back(self):
        self.scan.load_button.setToolTip("Open a scan file")
        scan_tip = "Locked while the scan runs. Stop it or wait until it ends."

        self.scan._set_scan_configuration_locked(True)
        for widget in self._locked_controls():
            self.assertFalse(widget.isEnabled())
            self.assertEqual(widget.toolTip(), scan_tip)
        self.assertEqual(self.scan.scan_button.toolTip(), "")
        self.assertEqual(self.scan.lineEdit.toolTip(), "")

        self.scan._set_scan_configuration_locked(False)
        self.assertEqual(self.scan.load_button.toolTip(), "Open a scan file")
        for widget in self._locked_controls()[:-2]:
            self.assertTrue(widget.isEnabled())
            self.assertEqual(widget.toolTip(), "")

    def test_queue_lock_tooltip_and_both_locks_together(self):
        queue_tip = (
            "Locked while the queue runs this scan. "
            "Stop the queue or wait until the scan ends."
        )
        scan_tip = "Locked while the scan runs. Stop it or wait until it ends."
        self.scan.scan_button_2.setToolTip("Start this scan")

        self.scan.set_queue_configuration_locked(True)
        for button in (self.scan.scan_button, self.scan.scan_button_1,
                       self.scan.scan_button_2, self.scan.scan_button_3):
            self.assertFalse(button.isEnabled())
            self.assertEqual(button.toolTip(), queue_tip)
        self.assertEqual(self.scan.load_button.toolTip(), queue_tip)

        self.scan._set_scan_configuration_locked(True)
        self.assertEqual(self.scan.load_button.toolTip(), scan_tip)
        self.assertEqual(self.scan.scan_button.toolTip(), queue_tip)

        self.scan._set_scan_configuration_locked(False)
        self.assertEqual(self.scan.load_button.toolTip(), queue_tip)
        self.assertFalse(self.scan.load_button.isEnabled())

        self.scan.set_queue_configuration_locked(False)
        self.assertEqual(self.scan.load_button.toolTip(), "")
        self.assertEqual(self.scan.scan_button_2.toolTip(), "Start this scan")
        self.assertTrue(self.scan.scan_button_2.isEnabled())


class FixedLevelTooltipTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])

    def test_controls_of_a_fixed_array_level_say_why_they_are_locked(self):
        levels = copy.deepcopy(ScanInfo["levels"])
        editor = AllLevelSetting(all_level_info=levels)
        self.addCleanup(editor.deleteLater)
        level = editor.verticalLayout.itemAt(0).widget()
        level.master_add_one_pb.setToolTip("Add a setter")
        setter = level.verticalLayout.itemAt(0).widget()

        level.individual_level_info[FIXED_AXIS_KEY] = {"channel": "andor_0_image", "name": "x"}
        level.apply_fixed_lock()

        expected = (
            "Locked: this level is an axis of the array getter andor_0_image. "
            "To edit it, untick that getter with the Getters button of the first unlocked level."
        )
        for widget in (level.master_add_one_pb, level.settle_time_spinbox, setter):
            self.assertFalse(widget.isEnabled())
            self.assertEqual(widget.toolTip(), expected)
        self.assertTrue(level.getters_pb.isEnabled())
        self.assertEqual(level.getters_pb.toolTip(), "Choose what this level records.")

        del level.individual_level_info[FIXED_AXIS_KEY]
        level.apply_fixed_lock()

        self.assertTrue(level.master_add_one_pb.isEnabled())
        self.assertEqual(level.master_add_one_pb.toolTip(), "Add a setter")
        self.assertEqual(level.settle_time_spinbox.toolTip(), "")
        self.assertEqual(setter.toolTip(), "")


if __name__ == "__main__":
    unittest.main()
