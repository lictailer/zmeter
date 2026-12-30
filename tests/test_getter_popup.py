"""The getter popup of the scan window (phase 2 U6). No hardware."""

import copy
import os
import tempfile
import unittest
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PyQt6 import QtWidgets

from core.scan import Scan
from core.scan_info import ScanInfo
from tests.test_array_getters import CATALOG, _ScanMainWindow

GETTERS = {"daq": ["A", "B", "C"], "lock": ["X"], "cam": ["spectrum", "frame"], "default": []}


class PopupCase(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])

    def make(self, getters=((), ()), plots=None):
        folder = tempfile.TemporaryDirectory(prefix="zmeter_getters_")
        self.addCleanup(folder.cleanup)
        self.main_window = _ScanMainWindow(Path(folder.name))
        info = copy.deepcopy(ScanInfo)
        for index, names in enumerate(getters):
            info["levels"][f"level{index}"]["getters"] = list(names) or ["none"]
        info["plots"] = plots or {"line_plots": {}, "image_plots": {}}
        self.scan = Scan(
            name="popup",
            info=info,
            setter_equipment_info={},
            getter_equipment_info=GETTERS,
            main_window=self.main_window,
        )
        self.addCleanup(self.main_window.deleteLater)
        self.addCleanup(self.scan.close)
        self.editor = self.scan.all_level_setting
        self.popup = self.editor.getter_popup

    def level(self, index):
        return self.editor.verticalLayout.itemAt(index).widget()

    def open(self, index):
        self.level(index).getters_pb.click()
        self.assertTrue(self.popup.isVisible())

    def devices(self):
        items = self.popup.device_list
        return [items.item(row).text() for row in range(items.count())]

    def device(self, name):
        names = [group.name for group in self.popup.groups]
        self.popup.device_list.setCurrentRow(names.index(name))

    def tick(self, token):
        self.popup.boxes[token].click()
        self.app.processEvents()

    def getters(self, index):
        return self.scan.info["levels"][f"level{index}"]["getters"]


class ChoiceTests(PopupCase):
    def test_getters_are_recorded_in_the_order_of_the_ticks(self):
        self.make()
        self.open(0)
        self.assertEqual(self.devices(), ["daq (0)", "lock (0)", "cam (0)"])
        self.tick("daq_C")
        self.device("lock")
        self.tick("lock_X")
        self.device("daq")
        self.tick("daq_A")
        self.assertEqual(self.getters(0), ["daq_C", "lock_X", "daq_A"])
        self.assertEqual(self.devices(), ["daq (2)", "lock (1)", "cam (0)"])
        self.assertEqual(self.level(0).record_label.text(), "Record: daq_C, lock_X, daq_A")
        self.tick("daq_C")
        self.tick("daq_C")
        self.assertEqual(self.getters(0), ["lock_X", "daq_A", "daq_C"])
        self.assertTrue(self.popup.isVisible())
        self.assertEqual(self.popup.selected_name(), "daq")

    def test_clear_all(self):
        self.make(getters=(("daq_A", "lock_X"), ("daq_B",)))
        self.open(0)
        self.popup.clear_button.click()
        self.assertEqual((self.getters(0), self.getters(1)), (["none"], ["daq_B"]))
        self.assertEqual(self.devices(), ["daq (0)", "lock (0)", "cam (0)"])
        self.assertFalse(self.popup.clear_button.isEnabled())
        self.assertEqual(self.level(0).record_label.text(), "Record: (none)")

    def test_the_popup_closes_with_its_level(self):
        self.make(getters=(["daq_A"], []))
        self.open(1)
        self.editor.delete_level()
        self.assertFalse(self.popup.isVisible())

    def test_averages_of_lower_levels(self):
        self.make(getters=(("daq_A", "lock_X"), ()))
        self.open(1)
        self.assertEqual(self.devices()[-1], "Average of level 0 (0)")
        self.device("Average of level 0")
        self.assertEqual([box.text() for box in self.popup.boxes.values()], ["daq_A", "lock_X"])
        self.tick("level0_average_lock_X")
        self.assertEqual(self.getters(1), ["level0_average_lock_X"])
        # An average goes with its getter.
        self.editor.set_getter(0, "lock_X", False)
        self.assertEqual(self.getters(1), ["none"])

    def test_a_missing_channel_is_red_and_can_be_unticked(self):
        self.make(getters=(("daq_gone", "old_0_V", "daq_A"), ()))
        self.open(0)
        self.assertEqual(self.devices(), ["daq (2)", "lock (0)", "cam (0)", "Not available (1)"])
        gone = self.popup.boxes["daq_gone"]
        self.assertEqual((gone.text(), gone.isChecked(), gone.styleSheet()), ("gone", True, "color: red"))
        self.assertIn("not available", gone.toolTip())
        self.tick("daq_gone")
        self.assertEqual(list(self.popup.boxes), ["daq_A", "daq_B", "daq_C"])
        self.device("Not available")
        self.tick("old_0_V")
        self.assertEqual(self.getters(0), ["daq_A"])
        self.assertEqual(self.devices(), ["daq (1)", "lock (0)", "cam (0)"])


class ArrayTests(PopupCase):
    def test_an_outer_level_shows_why_it_cannot_record_an_array(self):
        self.make()
        self.open(1)
        self.device("cam")
        box = self.popup.boxes["cam_spectrum"]
        self.assertFalse(box.isEnabled())
        self.assertEqual(box.text(), "spectrum: an array getter needs the innermost level")

    def test_an_array_getter_and_back(self):
        self.make(getters=(("daq_A",), ()))
        self.open(0)
        self.device("cam")
        self.tick("cam_spectrum")
        # The array adds a fixed level; the popup stays with its level.
        self.assertEqual((self.getters(0), self.getters(1)), (["cam_spectrum"], ["daq_A"]))
        self.assertEqual(self.popup.title.text(), "Getters of level 1")
        self.assertEqual(self.devices(), ["daq (1)", "lock (0)", "cam (1)", "Average of level 0 (0)"])
        self.assertTrue(self.popup.boxes["cam_spectrum"].isChecked())
        frame = self.popup.boxes["cam_frame"]
        self.assertFalse(frame.isEnabled())
        self.assertIn("its size differs from cam_spectrum", frame.text())
        self.tick("cam_spectrum")
        self.assertEqual(len(self.scan.info["levels"]), 2)
        self.assertEqual(self.getters(0), ["daq_A"])
        self.assertEqual(self.popup.title.text(), "Getters of level 0")
        self.assertTrue(self.popup.boxes["cam_frame"].isEnabled())

    def test_clear_all_removes_the_arrays_too(self):
        self.make(getters=(("daq_A",), ()))
        self.open(0)
        self.editor.set_getter(0, "cam_spectrum", True)
        self.popup.clear_button.click()
        self.assertEqual(len(self.scan.info["levels"]), 2)
        self.assertEqual(self.getters(0), ["none"])

    def test_the_popup_of_a_fixed_level(self):
        self.make()
        self.editor.set_getter(0, "cam_spectrum", True)
        self.open(0)
        self.assertEqual(self.devices(), ["cam (1)"])
        self.assertEqual(list(self.popup.boxes), ["cam_spectrum"])
        self.tick("cam_spectrum")
        self.assertFalse(self.popup.isVisible())
        self.assertEqual(len(self.scan.info["levels"]), 2)


class PlotTests(PopupCase):
    def test_the_other_plots_keep_their_channels(self):
        self.make(
            getters=(("daq_A", "daq_B", "lock_X"), ("daq_C",)),
            plots={
                "line_plots": {
                    "0": {"x": "level0", "y": "L0G0_daq_A"},
                    "1": {"x": "level0", "y": "L0G1_daq_B"},
                    "2": {"x": "level1", "y": "L1G0_daq_C"},
                },
                "image_plots": {"0": {"x": "level0", "y": "level1", "z": "L0G2_lock_X"}},
            },
        )
        self.open(0)
        self.tick("daq_A")
        plots = self.scan.info["plots"]
        self.assertEqual(
            [plot["y"] for plot in plots["line_plots"].values()], ["L0G0_daq_B", "L0G0_daq_B", "L1G0_daq_C"]
        )
        self.assertEqual(plots["image_plots"]["0"]["z"], "L0G1_lock_X")
        self.tick("daq_A")
        self.assertEqual(plots["image_plots"]["0"]["z"], "L0G1_lock_X")


class LockTests(PopupCase):
    def test_a_locked_editor_locks_an_open_popup(self):
        self.make()
        self.open(0)
        self.editor.setEnabled(False)
        self.assertFalse(self.popup.boxes["daq_A"].isEnabled())


if __name__ == "__main__":
    unittest.main()
