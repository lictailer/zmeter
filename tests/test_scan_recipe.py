"""Recipes (scan setting files and saved queues) without calculated values,
``format_version`` 3: ``core/scan_recipe.py``. No hardware."""

import copy
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import numpy as np

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PyQt6 import QtWidgets

from core.queue_files import read_queue, save_queue
from core.scan import Scan, read_scan_file
from core.scan_file_info import stamp_recipe, stamp_scan_payload
from core.scan_info import ScanInfo
from core.scan_messages import scan_file_problem
from core.scan_recipe import unpack_recipe
from tests.test_array_getters import _ScanMainWindow
from tests.test_scan_persistence import _PersistenceMainWindow

TESTS = Path(__file__).resolve().parent
OLD_RECIPES = TESTS / "fixtures" / "recipes_before_format_3"  # written before U7
LAB_TEST = TESTS / "lab_test"
SAME_RECIPE = {
    "galvo_map_vs_waveplate.json": LAB_TEST / "queue" / "02_labtest_galvo_map_vs_waveplate.json",
    "linecut_vs_nE.json": LAB_TEST / "queue" / "04_labtest_linecut_vs_nE.json",
    "shg_polar_parallel_series.json": LAB_TEST / "scans" / "2_shg_polar_parallel_series.json",
}
LEFT_OUT = ("destinations", "span", "setting_array", "data", "scan_log")


def _points(info):
    """Every list of points of a scan: the levels' arrays and each setter's."""
    return {
        name: (
            np.asarray(level["setting_array"], dtype=float).tolist(),
            [
                np.asarray(s["explicit_setting"] if s["explicit"] else s["linear_setting"]["destinations"], dtype=float)
                .tolist()
                for s in level["setters"].values()
            ],
        )
        for name, level in info["levels"].items()
    }


def _keys(value):
    if isinstance(value, dict):
        return set(value).union(*map(_keys, value.values()))
    return set().union(*map(_keys, value)) if isinstance(value, list) else set()


def _setter(start=0.0, end=1.0, points=11, **more):
    linear = {"start": start, "end": end, "points": points}
    linear.update({key: more.pop(key) for key in ("step", "mid", "span", "destinations") if key in more})
    return {"channel": "nidaq_0_AO0", "explicit": False, "linear_setting": linear, **more}


def _numbered(*setters):
    return ((f"setter{index}", setter) for index, setter in enumerate(setters))


def _info(*setters, method=""):
    return {
        "name": "probe",
        "levels": {"level0": {
            "setters": dict(_numbered(*setters)),
            "setting_method": method, "getters": ["none"],
        }},
        "plots": {"line_plots": {}, "image_plots": {}},
    }


class RecipeTests(unittest.TestCase):
    def test_a_recipe_leaves_out_what_zmeter_calculates_and_gets_it_back(self):
        explicit = [0.1, float("nan"), 3.0]
        info = _info(_setter(-0.3, 0.7, 7), _setter(explicit=2, explicit_setting=explicit), method="A,B")
        unpack_recipe(info)
        before = copy.deepcopy(info)

        recipe = json.loads(json.dumps(stamp_recipe(info)))

        np.testing.assert_equal(info, before)  # the scan itself is not changed
        self.assertEqual(recipe["format_version"], 3)
        self.assertEqual(list(recipe)[:2], ["format_version", "software"])
        self.assertFalse(_keys(recipe) & set(LEFT_OUT))
        linear, listed = recipe["levels"]["level0"]["setters"].values()
        self.assertEqual(set(linear), {"channel", "explicit", "linear_setting"})
        self.assertEqual(set(linear["linear_setting"]), {"start", "end", "step", "mid", "points"})
        self.assertIs(listed["explicit"], True)  # a Qt check box stores 2
        np.testing.assert_equal(listed["explicit_setting"], explicit)

        self.assertEqual(unpack_recipe(recipe), [])
        np.testing.assert_equal(_points(recipe), _points(info))
        self.assertEqual((recipe["data"], recipe["scan_log"]), ({}, []))

    def test_start_end_and_points_win_and_the_note_names_the_rest(self):
        cases = {
            "step": ({"step": 0.5}, "step"),
            "mid and step": ({"step": 0.5, "mid": 7}, "step and mid"),
            "span": ({"span": 3}, "span"),
            "list": ({"destinations": [0.0, 0.5, 1.0]}, "the list of points"),
        }
        for label, (wrong, words) in cases.items():
            with self.subTest(label):
                info = _info(_setter(), _setter(**wrong))
                self.assertEqual(unpack_recipe(info), [
                    f"level0 setter B (nidaq_0_AO0): {words} did not fit start, end and points. "
                    "Start, end and points are used."
                ])
                linear = info["levels"]["level0"]["setters"]["setter1"]["linear_setting"]
                self.assertAlmostEqual(linear["step"], 0.1)
                self.assertEqual((linear["mid"], linear["span"]), (0.5, 1.0))
                self.assertEqual(linear["destinations"], np.linspace(0, 1, 11).tolist())

    def test_rounded_or_unsigned_values_and_unused_sweeps_give_no_note(self):
        cases = {
            "rounded step": _setter(0, 1, 4, step=0.33333333),
            "step down without its sign": _setter(1, 0, 11, step=0.1),
            "one point keeps any step": _setter(1, 1, 1, step=0.1),
            "mid of a symmetric sweep": _setter(-1e6, 1e6, 5, mid=1e-8),
            "old copy of another sweep": _setter(destinations=np.linspace(0, 1, 11).tolist())
            | {"destinations": [1, 2, 3]},
            "explicit list in use": _setter(step=9, explicit=True, explicit_setting=[1, 2]),
        }
        for label, setter in cases.items():
            with self.subTest(label):
                info = _info(setter)
                self.assertEqual(unpack_recipe(info), [])
                np.testing.assert_equal(
                    info["levels"]["level0"]["setting_array"],
                    [[1, 2]] if setter["explicit"] else [setter["linear_setting"]["destinations"]],
                )

    def test_a_damaged_recipe_is_left_for_the_file_check(self):
        for damaged in (None, [], {"level0": None}, {"level0": {"setters": {"setter0": None}}},
                        {"level0": {"setters": {"setter0": {"linear_setting": {"start": "x"}}}}}):
            with self.subTest(damaged=damaged):
                self.assertEqual(unpack_recipe({"levels": damaged}), [])

    def test_an_impossible_number_of_points_is_refused_with_its_value(self):
        for points in (0, 2.5, True, 10**9):
            with self.subTest(points=points):
                info = _info(_setter(points=points))
                self.assertEqual(unpack_recipe(info), [])
                self.assertEqual(
                    scan_file_problem(info),
                    f"setter0 of its level0 cannot be a sweep with {points!r} points",
                )

    def test_recipes_written_before_format_3_have_the_same_points(self):
        for name, new in SAME_RECIPE.items():
            with self.subTest(name):
                raw = json.loads((OLD_RECIPES / name).read_text(encoding="utf-8"))
                notes = []
                old = read_scan_file(OLD_RECIPES / name, notes)
                self.assertEqual(notes, [])
                np.testing.assert_equal(_points(old), _points(read_scan_file(new)))
                for level, stored in raw["levels"].items():
                    np.testing.assert_equal(
                        old["levels"][level]["setting_array"], np.asarray(stored["setting_array"], dtype=float)
                    )
                self.assertLess(new.stat().st_size, (OLD_RECIPES / name).stat().st_size)


class RecipeWindowTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])

    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="zmeter_recipe_")
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.main_window = _PersistenceMainWindow(self.root)
        self.addCleanup(self.main_window.deleteLater)

    def _window(self, path=None, main_window=None):
        info = copy.deepcopy(ScanInfo)
        info["plots"] = {"line_plots": {}, "image_plots": {}}
        scan = Scan(name="probe", info=info, setter_equipment_info={}, getter_equipment_info={},
                    main_window=main_window or self.main_window)
        self.addCleanup(scan.deleteLater)
        self.addCleanup(scan.close)
        if path is not None:
            with mock.patch("core.scan.QFileDialog.getOpenFileName", return_value=(str(path), "")):
                scan.when_load_clicked()
        return scan

    def _save_setting(self, scan, name):
        with mock.patch("core.scan.QFileDialog.getSaveFileName", return_value=(str(self.root / name), "")):
            return Path(scan.when_save_setting_clicked())

    def test_points_are_identical_after_save_and_load(self):
        files = sorted(OLD_RECIPES.glob("*.json")) + sorted(
            path for path in LAB_TEST.glob("*/*.json") if "levels" in json.loads(path.read_text(encoding="utf-8"))
        )
        self.assertGreater(len(files), 15)
        for path in files:
            with self.subTest(path.name):
                first = self._window(path)
                used = _points(first.setting_payload())
                saved = self._save_setting(first, "saved.json")
                self.assertFalse(_keys(json.loads(saved.read_text(encoding="utf-8"))) & set(LEFT_OUT))
                again = self._window(saved).setting_payload()
                np.testing.assert_equal(_points(again), used)

    def test_every_kind_of_level_from_an_older_file_and_back(self):
        """Fixed levels of an array getter, a sweep down, one point, NaN,
        an explicit list and a setting method, first as a format 2 file."""
        window = _ScanMainWindow(self.root)
        self.addCleanup(window.deleteLater)
        scan = self._window(main_window=window)
        editor = scan.all_level_setting
        editor.set_getter(0, "cam_frame", True)
        level = scan.info["levels"][f"level{editor.fixed_level_count()}"]
        level["setters"] = dict(_numbered(
            _setter(1.0, -1.0, 5), _setter(2.0, 2.0, 1), _setter(float("nan"), float("nan"), 1),
            _setter(explicit=True, explicit_setting=[0.3, float("nan"), 0.1]),
        ))
        level["setting_method"] = "A+D,B,C"
        unpack_recipe(scan.info)
        old = self.root / "format_2.json"
        old.write_text(json.dumps(stamp_scan_payload(scan.info), default=list), encoding="utf-8")
        self.assertIn('"format_version": 2', old.read_text(encoding="utf-8"))

        loaded = self._window(old, main_window=window)
        used = _points(loaded.setting_payload())
        np.testing.assert_equal(used, _points(scan.info))
        self.assertEqual(len(used), len(ScanInfo["levels"]) + 2)
        again = self._window(self._save_setting(loaded, "new.json"), main_window=window)
        np.testing.assert_equal(_points(again.setting_payload()), used)

    def test_load_says_when_the_values_of_a_sweep_disagree(self):
        path = self.root / "typed_by_hand.json"
        path.write_text(json.dumps(_info(_setter(step=0.5)) | {"format_version": 3}), encoding="utf-8")
        scan = self._window(path)
        note = "level0 setter A (nidaq_0_AO0): step did not fit start, end and points."
        self.assertIn(note, scan.message_line.message())
        self.assertIn("1 channel not available on this setup", scan.message_line.message())
        self.assertIn(note, "\n".join(scan._display_log_history))
        self.assertEqual(scan.info["levels"]["level0"]["setters"]["setter0"]["linear_setting"]["points"], 11)

    def test_a_saved_queue_is_small_and_passes_the_notes_on(self):
        good = read_scan_file(OLD_RECIPES / "linecut_vs_nE.json")
        folder = self.root / "queue"
        save_queue(str(folder), [{"scan": good}, {"manual_set": {"channel": "nidaq_0_AO0", "value": 1.0}}])
        scan_file = next(folder.glob("01_*.json"))
        written = json.loads(scan_file.read_text(encoding="utf-8"))
        self.assertEqual(written["format_version"], 3)
        self.assertFalse(_keys(written) & set(LEFT_OUT))
        item = read_queue(str(folder))[0]
        self.assertEqual(item["notes"], [])
        np.testing.assert_equal(_points(item["scan"]), _points(good))

        written["levels"]["level0"]["setters"]["setter0"]["linear_setting"]["mid"] = 99
        scan_file.write_text(json.dumps(written), encoding="utf-8")
        self.assertIn("mid did not fit", read_queue(str(folder))[0]["notes"][0])

    def test_a_finished_data_file_keeps_its_keys_and_lists(self):
        scan = self._window(OLD_RECIPES / "linecut_vs_nE.json")
        scan.update_alllevel_setting_array()
        scan.info["data"] = [np.zeros((1, 11))]
        path = self.root / "autosave.json"
        scan.auto_backup(True)
        before = json.loads((OLD_RECIPES / "linecut_vs_nE.json").read_text(encoding="utf-8"))
        saved = json.loads(path.read_text(encoding="utf-8"))
        self.assertEqual(saved["format_version"], 2)
        for name, level in before["levels"].items():
            self.assertLessEqual(set(level), set(saved["levels"][name]))
            self.assertEqual(saved["levels"][name]["setting_array"], level["setting_array"])
            for key, setter in level["setters"].items():
                self.assertEqual(set(saved["levels"][name]["setters"][key]), set(setter))
                self.assertEqual(
                    set(saved["levels"][name]["setters"][key]["linear_setting"]), set(setter["linear_setting"])
                )
        # Reading it changes nothing either.
        loaded = read_scan_file(path)
        self.assertEqual(loaded["levels"], saved["levels"])


if __name__ == "__main__":
    unittest.main()
