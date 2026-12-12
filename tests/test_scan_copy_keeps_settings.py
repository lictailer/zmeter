"""A scan copied between the Scan list blocks keeps what its window shows.

Dragging a scan from Availables to the Queue (or from Past back to the Queue)
builds a new scan from ScanItem.snapshot_info().  Two things did not survive:

* a setting method typed into the level editor (``A+B,C+D``) was only stored
  when the scan started or was saved, so the copy went back to the method the
  scan was created or loaded with;
* a ``plots_per_page`` value that is not one of the layout texts (the scan
  template's ``4``, the scan planner's ``"4"``) was ignored on load, so the
  window kept whatever layout it showed before.
"""

import copy
import importlib.util
import json
import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PyQt6 import QtWidgets

from core.scan import plots_per_page_choice, read_scan_file
from core.scan_info import ScanInfo
from core.scanlist import ScanItem, ScanListWidget
from tests.test_scan_persistence import _PersistenceMainWindow

REPO = Path(__file__).resolve().parents[1]
PLANNER = REPO / "skills" / "zmeter-scan-planner" / "scripts" / "build_plan.py"

SETTERS = {"dev": ["a", "b", "c", "d"], "default": ["wait", "count"]}
GETTERS = {"dev": ["x"]}
LAYOUTS = ["2x1", "2x2", "2x4", "3x3", "3x4"]


def _planner():
    spec = importlib.util.spec_from_file_location("zmeter_build_plan_layouts", PLANNER)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class _ScanItemCase(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])

    def setUp(self):
        self.temp_directory = tempfile.TemporaryDirectory(prefix="zmeter_scan_copy_")
        self.addCleanup(self.temp_directory.cleanup)
        self.output_root = Path(self.temp_directory.name)
        self.main_window = _PersistenceMainWindow(self.output_root)
        self.items = []
        self.addCleanup(self._cleanup_widgets)

    def _cleanup_widgets(self):
        for item in self.items:
            item.scan.close()
            item.scan.deleteLater()
            item.deleteLater()
        self.main_window.close()
        self.main_window.deleteLater()
        self.app.processEvents()

    def new_item(self, info=None):
        item = ScanItem(
            name="probe",
            info=copy.deepcopy(ScanInfo) if info is None else info,
            setter_equipment_info=SETTERS,
            main_window=self.main_window,
            getter_equipment_info=GETTERS,
        )
        self.items.append(item)
        return item

    def copy_to_another_list(self, item):
        """What ScanListWidget.dropEvent does for a scan from another list."""
        target_list = SimpleNamespace(
            setter_equipment_info=SETTERS,
            getter_equipment_info=GETTERS,
        )
        clone = ScanListWidget.clone_scan_item(target_list, item)
        self.items.append(clone)
        return clone

    @staticmethod
    def level_widget(item, level=0):
        return dict(item.scan.all_level_setting._iter_level_widgets())[level]

    @staticmethod
    def select_layout(item, layout):
        box = item.scan.PlotsPerPage
        box.setCurrentIndex(box.findText(layout))


class SettingMethodCopyTests(_ScanItemCase):
    def four_setter_item(self, method="A+B,C+D"):
        item = self.new_item()
        widget = self.level_widget(item)
        while len(widget.individual_level_info["setters"]) < 4:
            widget.master_add_one_pb.click()
        widget.enable_setting_method_checkBox.setChecked(True)
        widget.setting_method_le.setText(method)
        return item

    def test_typed_method_is_kept_by_a_copy(self):
        item = self.four_setter_item()

        clone = self.copy_to_another_list(item)

        self.assertEqual(
            clone.scan.info["levels"]["level0"]["setting_method"], "A+B,C+D"
        )
        widget = self.level_widget(clone)
        self.assertEqual(widget.setting_method_le.text(), "A+B,C+D")
        self.assertTrue(widget.enable_setting_method_checkBox.isChecked())

    def test_typed_method_is_kept_by_a_copy_of_the_copy(self):
        clone = self.copy_to_another_list(self.four_setter_item())

        second = self.copy_to_another_list(clone)

        self.assertEqual(self.level_widget(second).setting_method_le.text(), "A+B,C+D")

    def test_method_edited_in_the_copy_does_not_change_the_original(self):
        item = self.four_setter_item()
        clone = self.copy_to_another_list(item)

        self.level_widget(clone).setting_method_le.setText("A+B+C+D")

        self.assertEqual(self.level_widget(item).setting_method_le.text(), "A+B,C+D")
        self.assertEqual(
            item.snapshot_info()["levels"]["level0"]["setting_method"], "A+B,C+D"
        )

    def test_unticked_method_is_copied_as_no_method(self):
        item = self.four_setter_item()
        self.level_widget(item).enable_setting_method_checkBox.setChecked(False)

        clone = self.copy_to_another_list(item)

        self.assertEqual(clone.scan.info["levels"]["level0"]["setting_method"], "")
        self.assertFalse(
            self.level_widget(clone).enable_setting_method_checkBox.isChecked()
        )

    def test_typed_method_is_kept_when_the_level_editor_is_rebuilt(self):
        item = self.four_setter_item()

        item.scan.all_level_setting._rebuild_widgets()

        self.assertEqual(self.level_widget(item).setting_method_le.text(), "A+B,C+D")

    def test_copy_builds_its_setting_array_from_the_typed_method(self):
        clone = self.copy_to_another_list(self.four_setter_item())
        original = self.four_setter_item()

        clone.scan.update_alllevel_setting_array()
        original.scan.update_alllevel_setting_array()

        level = clone.scan.all_level_setting.all_level_info["level0"]
        expected = original.scan.all_level_setting.all_level_info["level0"]
        self.assertEqual(level["setting_method"], "A+B,C+D")
        self.assertEqual(
            json.dumps(level["setting_array"], default=lambda array: array.tolist()),
            json.dumps(expected["setting_array"], default=lambda array: array.tolist()),
        )


class PlotsPerPageTests(_ScanItemCase):
    def test_layout_texts_are_the_window_choices(self):
        box = self.new_item().scan.PlotsPerPage
        self.assertEqual([box.itemText(i) for i in range(box.count())], LAYOUTS)

    def test_stored_value_is_read_as_a_layout(self):
        cases = {
            "2x1": "2x1", "3x4": "3x4", " 2x4 ": "2x4",
            4: "2x2", "4": "2x2", 2: "2x1", 8: "2x4", "9": "3x3", 12: "3x4",
            1: "2x1", 5: "2x4", 10: "3x4", 40: "3x4",
            0: None, "": None, "many": None, "4x4": None,
        }
        for value, layout in cases.items():
            with self.subTest(value=value):
                self.assertEqual(plots_per_page_choice(value, LAYOUTS), layout)

    def test_new_scan_shows_the_stored_layout(self):
        for value, layout in (("3x3", "3x3"), (8, "2x4"), ("4", "2x2"), ("2x1", "2x1")):
            with self.subTest(value=value):
                info = copy.deepcopy(ScanInfo)
                info["plots_per_page"] = value
                item = self.new_item(info)
                self.assertEqual(item.scan.PlotsPerPage.currentText(), layout)

    def test_loaded_plot_count_replaces_the_layout_shown_before(self):
        item = self.new_item()
        self.select_layout(item, "3x4")
        loaded = copy.deepcopy(ScanInfo)
        loaded["plots_per_page"] = "4"

        item.scan.load_info(loaded, str(self.output_root / "planned.json"))

        self.assertEqual(item.scan.PlotsPerPage.currentText(), "2x2")

    def test_loaded_file_without_a_known_layout_keeps_the_layout_shown(self):
        for value in (None, "many"):
            with self.subTest(value=value):
                item = self.new_item()
                self.select_layout(item, "3x3")
                loaded = copy.deepcopy(ScanInfo)
                if value is None:
                    loaded.pop("plots_per_page", None)
                else:
                    loaded["plots_per_page"] = value

                item.scan.load_info(loaded, str(self.output_root / "old.json"))

                self.assertEqual(item.scan.PlotsPerPage.currentText(), "3x3")

    def test_layout_is_kept_by_a_copy_and_a_copy_of_the_copy(self):
        for layout in LAYOUTS:
            with self.subTest(layout=layout):
                item = self.new_item()
                self.select_layout(item, layout)

                clone = self.copy_to_another_list(item)
                second = self.copy_to_another_list(clone)

                self.assertEqual(clone.scan.PlotsPerPage.currentText(), layout)
                self.assertEqual(second.scan.PlotsPerPage.currentText(), layout)
                self.assertEqual(second.snapshot_info()["plots_per_page"], layout)

    def test_layout_is_kept_by_save_setting_and_load(self):
        item = self.new_item()
        self.select_layout(item, "2x4")
        path = self.output_root / "saved.json"
        path.write_text(
            json.dumps(item.scan.setting_payload(), default=lambda array: array.tolist()),
            encoding="utf-8",
        )
        other = self.new_item()
        self.select_layout(other, "3x4")

        other.scan.load_info(read_scan_file(path), str(path))
        clone = self.copy_to_another_list(other)

        self.assertEqual(other.scan.PlotsPerPage.currentText(), "2x4")
        self.assertEqual(clone.scan.PlotsPerPage.currentText(), "2x4")

    def test_planner_layouts_match_the_window(self):
        planner = _planner()
        self.assertEqual([layout for layout, _ in planner.PLOT_LAYOUTS], LAYOUTS)
        for layout, size in planner.PLOT_LAYOUTS:
            rows, columns = (int(part) for part in layout.split("x"))
            self.assertEqual(rows * columns, size)
        chosen = {count: planner.plots_per_page(count) for count in (0, 1, 2, 3, 4, 5, 8, 9, 10, 12, 13)}
        self.assertEqual(
            chosen,
            {0: "2x1", 1: "2x1", 2: "2x1", 3: "2x2", 4: "2x2", 5: "2x4", 8: "2x4",
             9: "3x3", 10: "3x4", 12: "3x4", 13: "3x4"},
        )


if __name__ == "__main__":
    unittest.main()
