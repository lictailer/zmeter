"""Plots change while a scan runs, and Resume reads the settings again
(experience update part 3, items 3.5 and 3.2). No hardware."""

import copy
import os
import threading
import unittest
from unittest import mock

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import numpy as np
from PyQt6 import QtWidgets

from core.all_plots import ImagePlot, LinePlot
from core.scan import Scan
from core.scan_info import ScanInfo
from core.scan_logic import ScanLogic

NAN = np.nan


def level(channel, points, getter):
    return {
        "setters": {
            "setter0": {"channel": channel, "explicit": True, "explicit_setting": points, "linear_setting": {},
                        "destinations": points}
        },
        "setting_array": np.array([points], dtype=float),
        "setting_method": "[0]",
        "getters": [getter],
        "setting_time": 0.0,
        "initial_wait_time": 0.0,
        "manual_set_before": [],
        "manual_set_after": [],
    }


class PlotTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])

    def setUp(self):
        info = copy.deepcopy(ScanInfo)
        info["plots"] = {"line_plots": {}, "image_plots": {}}
        self.scan = Scan(info=info, name="live", main_window=None)
        self.addCleanup(self.app.processEvents)
        self.addCleanup(self.scan.deleteLater)
        self.addCleanup(self.scan.close)
        levels = {"level0": level("a_A", [0.0, 1.0, 2.0], "a_X"), "level1": level("b_B", [5.0, 6.0], "b_Y")}
        self.scan.info["levels"] = levels
        self.scan.all_plot_setting.set_level_info(levels)
        for page in self.scan.graphing_plots:
            page.set_level_info(levels)
        # The second sweep has only its first point.
        self.data = [np.array([[[1.0, 2.0, 3.0], [4.0, NAN, NAN]]]), np.array([[7.0, 8.0]])]

    def start(self):
        self.scan._scan_state = "running"
        self.addCleanup(setattr, self.scan, "_scan_state", "idle")
        self.point([0, 1])

    def point(self, indices):
        self.scan.new_data([self.data, indices, {"source_level": 0, "changed_getter_indices": [0], "phase": "direct"}])

    def plots(self):
        self.app.processEvents()
        self.scan.flush_live_display()
        return [plot for page in self.scan.graphing_plots for plot in page.plot_widgets()]

    def test_a_plot_added_during_the_scan_shows_the_points_measured_so_far(self):
        self.start()
        self.scan.all_plot_setting.pushButton_add_line.click()
        self.scan.all_plot_setting.pushButton_add_image.click()
        line, image = self.plots()
        self.assertIsInstance(line, LinePlot)
        self.assertIsInstance(image, ImagePlot)
        np.testing.assert_array_equal(line.y_coordinates, [4.0, NAN, NAN])
        np.testing.assert_array_equal(image.data, [[1.0, 2.0, 3.0], [4.0, NAN, NAN]])
        # The next point goes into both, and the data stay as they are.
        self.data[0][0, 1, 1] = 5.0
        self.point([1, 1])
        np.testing.assert_array_equal(line.y_coordinates, [4.0, 5.0, NAN])
        np.testing.assert_array_equal(image.data, [[1.0, 2.0, 3.0], [4.0, 5.0, NAN]])

    def test_changing_and_removing_a_plot(self):
        self.scan.all_plot_setting.pushButton_add_line.click()
        self.start()
        setting = self.scan.all_plot_setting.verticalLayout_line.itemAt(0).widget()
        setting.comboBox_x.setCurrentText("level1")
        (line,) = self.plots()
        self.assertEqual(line.y_name, "L1G0_b_Y")
        np.testing.assert_array_equal(line.y_coordinates, [7.0, 8.0])
        self.assertEqual(self.scan.info["plots"]["line_plots"]["0"]["x"], "level1")
        self.scan.all_plot_setting.pushButton_delete_line.click()
        self.assertEqual(self.plots(), [])

    def test_more_plots_per_page(self):
        self.scan.PlotsPerPage.setCurrentText("2x1")
        for _ in range(3):
            self.scan.all_plot_setting.pushButton_add_line.click()
        self.start()
        self.scan.PlotsPerPage.setCurrentText("2x2")
        self.plots()
        self.assertEqual([len(page.plot_widgets()) for page in self.scan.graphing_plots], [3, 0, 0])

    def test_without_a_scan_the_plots_wait_for_the_next_start(self):
        self.scan.all_plot_setting.pushButton_add_line.click()
        self.assertEqual(self.plots(), [])

    def test_the_plots_of_an_array_readout(self):
        """The fixed level of a spectrum: the row of the current point."""
        self.scan.logic.fixed_level_count = 1
        self.start()
        self.scan.all_plot_setting.pushButton_add_line.click()
        self.scan.all_plot_setting.pushButton_add_image.click()
        line, image = self.plots()
        np.testing.assert_array_equal(line.y_coordinates, [4.0, NAN, NAN])
        np.testing.assert_array_equal(image.data, [[1.0, 2.0, 3.0], [4.0, NAN, NAN]])

    def test_plots_and_save_setting_stay_usable(self):
        self.scan._set_scan_configuration_locked(True)
        self.scan.set_queue_configuration_locked(True)
        for widget in (self.scan.PlotsPerPage, self.scan.all_plot_setting, self.scan.save_setting_button):
            self.assertTrue(widget.isEnabledTo(self.scan))
        self.assertFalse(self.scan.all_level_setting.isEnabledTo(self.scan))
        self.assertFalse(self.scan.load_button.isEnabledTo(self.scan))


class ResumeTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])

    def pause(self, release):
        """Run the gate paused; ``release`` ends the wait."""
        logic = ScanLogic()
        logic.setup_capture = mock.Mock()
        logic.setup_capture.take.return_value = {"devices": {"a": {"fields": {"f": 2}}}}
        logic.completed_points = 4
        got = []
        logic.sig_setup_snapshot.connect(lambda kind, snapshot: got.append((kind, snapshot)))
        logic.request_pause()
        timer = threading.Timer(0.1, release(logic))
        timer.start()
        self.addCleanup(timer.join)
        return logic, logic._pause_gate(), got

    def test_resume_reads_the_settings_again(self):
        logic, stopped, got = self.pause(lambda logic: logic.request_resume)
        self.assertFalse(stopped)
        self.assertEqual(got, [("resume", {"devices": {"a": {"fields": {"f": 2}}}, "point": 4})])
        self.assertFalse(logic._pause_gate())  # not paused: no other reading
        self.assertEqual(len(got), 1)

    def test_a_stop_while_paused_reads_nothing(self):
        _logic, stopped, got = self.pause(lambda logic: logic.request_stop)
        self.assertTrue(stopped)
        self.assertEqual(got, [])

    def test_the_scan_keeps_every_resume_and_logs_what_changed(self):
        scan = Scan(info=copy.deepcopy(ScanInfo), name="resume", main_window=None)
        self.addCleanup(scan.deleteLater)
        self.addCleanup(scan.close)
        scan.info["setup"] = {}
        scan._on_setup_snapshot("start", {"devices": {"a": {"fields": {"f": 1, "g": 1}}}})
        with mock.patch.object(scan, "_log_warning") as warning:
            for point, value in ((3, 1), (8, 2)):
                scan._on_setup_snapshot(
                    "resume", {"devices": {"a": {"fields": {"f": value, "g": 1}}}, "point": point}
                )
        warning.assert_called_once()
        self.assertIn("Resumed at point 8", warning.call_args.args[0])
        self.assertIn("a.f", warning.call_args.args[0])
        self.assertNotIn("a.g", warning.call_args.args[0])
        self.assertEqual([s["point"] for s in scan.info["setup"]["snapshots_resume"]], [3, 8])


if __name__ == "__main__":
    unittest.main()
