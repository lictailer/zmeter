"""The offline scan editor's rules against ZMeter's own code.

skills/zmeter-scan-editor/zmeter_scan_editor.html is one HTML file that works
without ZMeter, so it carries a JavaScript copy of the scan rules and file
formats. These tests run that copy (the ``zmeter-core`` script block) in Qt's
JavaScript engine next to the code it copies, and load the files it writes with
ZMeter's loaders. A change to the scan rules or formats shows up here.

The page itself (buttons, dialogs) needs a browser and is not covered.
"""

import copy
import io
import json
import os
import random
import re
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path

import numpy as np

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PyQt6 import QtWidgets
from PyQt6.QtQml import QJSEngine

from core import array_levels, channel_check, queue_files
from core.all_plot_settings import IndividualImagePlotSetting, IndividualLinePlotSetting
from core.array_getters import ArrayInfo
from core.brakets import Brakets
from core.individual_setter import ExplicitSetting, LinearSetting
from core.scan import Scan, plots_per_page_choice, read_scan_file
from core.scan_file_info import RECIPE_FORMAT_VERSION
from core.scan_info import ScanInfo
from core.scan_logic import ScanLogic
from core.scan_messages import scan_file_problem
from core.scan_recipe import unpack_recipe
from core.setup_capture import system_export
from tests.test_scan_persistence import _PersistenceMainWindow
from tests.test_system_export import fake_main_window

REPO = Path(__file__).resolve().parents[1]
PAGE = REPO / "skills" / "zmeter-scan-editor" / "zmeter_scan_editor.html"
LAB_TEST = REPO / "tests" / "lab_test"
SCAN_FILES = sorted(
    path
    for folder in ("scans", "queue", "queue_shift_compensation")
    for path in (LAB_TEST / folder).glob("*.json")
    if path.name != queue_files.QUEUE_FILE
)
SHAPES = {
    "andor_0_spectrum": (("pixel",), (16,)),
    "andor_0_background": (("pixel",), (16,)),
    "andor_0_image": (("row", "column"), (4, 6)),
}


class _ArrayCatalog:
    def is_array(self, channel):
        return channel in SHAPES

    def info(self, channel):
        if channel not in SHAPES:
            return None
        axes, shape = SHAPES[channel]
        values = tuple(tuple(float(i) for i in range(n)) for n in shape)
        return ArrayInfo(channel, axes, shape, values, "counts")


class _Core:
    """The page's ZM object. Values cross as JSON text, NaN included."""

    def __init__(self):
        match = re.search(
            r'<script id="zmeter-core">\n(.*?)</script>', PAGE.read_text(encoding="utf-8"), re.DOTALL
        )
        self.engine = QJSEngine()
        self._run(match.group(1))

    def _run(self, source):
        value = self.engine.evaluate(source)
        if value.isError():
            raise RuntimeError(f"{value.toString()} (line {value.property('lineNumber').toInt()})")
        return value

    def __call__(self, expression, **values):
        """Evaluate expression with the given names defined; return its value."""
        names = ", ".join(values)
        texts = ", ".join(f"ZM.parseJson({json.dumps(json.dumps(v))})" for v in values.values())
        # NaN crosses as the string "NaN" in arguments; the page restores it
        # the same way when it reads a file.
        return json.loads(
            self._run(f"(function({names}) {{ return ZM.writeJson({expression}); }})({texts})").toString()
        )


def _plain(value):
    """NumPy arrays as lists, so payloads can be compared."""
    if isinstance(value, dict):
        return {key: _plain(item) for key, item in value.items()}
    if isinstance(value, (list, tuple, np.ndarray)):
        return [_plain(item) for item in value]
    return value.item() if isinstance(value, np.generic) else value


def _comparable(payload):
    """A scan payload without its stamp and without the unused copy of linear sweeps.

    ZMeter reads a linear setter's values from ``linear_setting``. After Load it
    leaves the default sweep in the setter's own ``destinations``, so that key
    is compared for value lists only.
    """
    payload = _plain(payload)
    for stamp in ("software", "format_version"):
        payload.pop(stamp, None)
    for level in payload["levels"].values():
        for setter in level["setters"].values():
            if not setter["explicit"]:
                setter.pop("destinations")
    return payload


class ScanEditorTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])
        cls.zm = _Core()

    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="zmeter_editor_")
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)

    def assertSame(self, actual, expected, path=""):
        """Equal structure and exactly equal numbers; NaN equals NaN, 1 equals 1.0."""
        actual, expected = _plain(actual), _plain(expected)
        if isinstance(expected, dict):
            self.assertIsInstance(actual, dict, path)
            self.assertEqual(set(actual), set(expected), path)
            for key in expected:
                self.assertSame(actual[key], expected[key], f"{path}/{key}")
        elif isinstance(expected, list):
            self.assertIsInstance(actual, list, path)
            self.assertEqual(len(actual), len(expected), path)
            for index, (left, right) in enumerate(zip(actual, expected)):
                self.assertSame(left, right, f"{path}/{index}")
        elif isinstance(expected, float) and np.isnan(expected):
            self.assertTrue(isinstance(actual, float) and np.isnan(actual), f"{path}: {actual!r}")
        else:
            self.assertEqual(actual, expected, path)

    def _scan_window(self, array_catalog=None):
        main_window = _PersistenceMainWindow(self.root)
        if array_catalog is not None:
            main_window.array_catalog = array_catalog
        info = copy.deepcopy(ScanInfo)
        info["plots"] = {"line_plots": {}, "image_plots": {}}
        scan = Scan(
            name="probe", info=info, setter_equipment_info={}, getter_equipment_info={}, main_window=main_window
        )

        def cleanup():
            scan.close()
            scan.deleteLater()
            main_window.deleteLater()
            self.app.processEvents()

        self.addCleanup(cleanup)
        return scan

    def _write(self, text, name="scan.json"):
        path = self.root / name
        path.write_text(text, encoding="ascii")  # ZMeter reads with the Windows encoding
        return path

    def _export(self, text):
        """Open a scan file's text in the editor and export it unchanged."""
        return self.zm("ZM.scanText(ZM.readScan(text).info)", text=text)

    # --- formats -----------------------------------------------------------

    def test_constants_match_zmeter(self):
        self.assertEqual(self.zm("ZM.FORMAT_VERSION"), RECIPE_FORMAT_VERSION)
        self.assertEqual(self.zm("ZM.QUEUE_FILE"), queue_files.QUEUE_FILE)
        self.assertEqual(self.zm("ZM.FIXED"), array_levels.FIXED_AXIS_KEY)
        combo = self._scan_window().PlotsPerPage
        layouts = [combo.itemText(index) for index in range(combo.count())]
        self.assertEqual(sorted(self.zm("ZM.PLOT_LAYOUTS")), sorted(layouts))
        for value in (*layouts, 1, 4, "4", 5, 9, 12, 40, 0, "x", None):
            with self.subTest(value=value):
                self.assertEqual(self.zm("ZM.plotLayout(value)", value=value), plots_per_page_choice(value, layouts))

    def test_unchanged_scans_export_as_zmeter_saves_them(self):
        self.assertGreater(len(SCAN_FILES), 10)
        for path in SCAN_FILES:
            with self.subTest(path=path.name):
                window = self._scan_window()
                window.load_info(read_scan_file(path), str(path))
                expected = window.setting_payload()
                exported = self._write(self._export(path.read_text(encoding="utf-8")))
                actual = read_scan_file(exported)
                self.assertEqual(actual["software"]["source"], "zmeter-scan-editor")
                self.assertEqual(actual["format_version"], RECIPE_FORMAT_VERSION)
                self.assertSame(_comparable(actual), _comparable(expected))
                # And ZMeter reads the exported file back to the same scan.
                again = self._scan_window()
                again.load_info(read_scan_file(exported), str(exported))
                self.assertSame(_comparable(again.setting_payload()), _comparable(expected))

    def test_finished_scan_keeps_settings_and_drops_the_measurement(self):
        info = json.loads(SCAN_FILES[0].read_text(encoding="utf-8"))
        info["data"] = {"0": [[1.0, float("nan")]]}
        info["setup"] = {"start": {}}
        info["scan_log"] = ["started"]
        info["questionnaire"] = {"enabled": True, "record": {"a": 1}}
        info["comments"] = 'Vbg sweep at 3.4 K, "NaN" in µA — ok'
        info["lab_key"] = {"kept": [1, 2.5]}
        result = self.zm("ZM.readScan(text)", text=json.dumps(info))
        self.assertTrue(result["hadData"])
        exported = read_scan_file(self._write(self._export(json.dumps(info))))
        self.assertEqual(exported["data"], {})
        self.assertEqual(exported["scan_log"], [])
        self.assertNotIn("setup", exported)
        self.assertEqual(exported["questionnaire"], {"enabled": True, "record": None})
        self.assertEqual(exported["comments"], info["comments"])
        self.assertEqual(exported["lab_key"], info["lab_key"])

    def test_files_that_are_not_scans_are_refused(self):
        scan = json.loads(SCAN_FILES[0].read_text(encoding="utf-8"))
        for text, message in (
            ("{", "not a JSON file"),
            ("[]", "not a ZMeter scan file"),
            (json.dumps({**scan, "format_version": RECIPE_FORMAT_VERSION + 1}), "newer ZMeter"),
            ((LAB_TEST / "queue" / "queue.json").read_text(encoding="utf-8"), "open the whole queue folder"),
        ):
            with self.subTest(message=message), self.assertRaisesRegex(RuntimeError, message):
                self.zm("ZM.readScan(text)", text=text)

    def test_new_scan_opens_in_zmeter(self):
        path = self._write(self.zm("ZM.scanText(ZM.newScan('fresh'))"))
        window = self._scan_window()
        window.load_info(read_scan_file(path), str(path))
        self.assertEqual(window.lineEdit.text(), "fresh")
        self.assertEqual(channel_check.level_problems(window.setting_payload()), [("level0", "no setter channel")])

    def test_queue_folder_reads_back_in_zmeter(self):
        for folder in ("queue", "queue_shift_compensation"):
            with self.subTest(folder=folder):
                source = LAB_TEST / folder
                queue = json.loads((source / "queue.json").read_text(encoding="utf-8"))
                queue["stop_on_failure"] = True  # a key the tool does not know
                texts = {
                    entry["scan"]: (source / entry["scan"]).read_text(encoding="utf-8")
                    for entry in queue["items"] if "scan" in entry
                }
                files = self.zm(
                    "(function (list) { return ZM.queueFiles(list.entries.map(function (entry) {"
                    " return entry.file ? {scan: ZM.readScan(texts[entry.file]).info, entry: entry.entry} : entry;"
                    " }), list.extra); })(ZM.readQueueList(text))",
                    text=json.dumps(queue), texts=texts,
                )
                target = self.root / folder
                target.mkdir()
                for file in files:
                    (target / file["name"]).write_text(file["text"], encoding="ascii")
                expected, actual = queue_files.read_queue(source), queue_files.read_queue(target)
                self.assertEqual(
                    [item.get("manual_set") or item["scan"]["name"] for item in actual],
                    [item.get("manual_set") or item["scan"]["name"] for item in expected],
                )
                self.assertEqual(
                    [Path(item["path"]).name for item in actual if "scan" in item],
                    [Path(item["path"]).name for item in expected if "scan" in item],
                )
                self.assertTrue(json.loads((target / "queue.json").read_text())["stop_on_failure"])

    def test_file_names_match_zmeter(self):
        for name in ("plain", " a/b:c*.. ", "", None, "3.4 K", "...", "ünï"):
            with self.subTest(name=name):
                self.assertEqual(self.zm("ZM.fileStem(name)", name=name), queue_files._file_stem(name))

    def test_system_export_is_read(self):
        main_window = fake_main_window()
        main_window.channels.readout_channels()["andor_0"] = ["spectrum", "image"]
        main_window.array_catalog = _ArrayCatalog()
        text = system_export.export_markdown(
            system_export.system_info(main_window), {}, [], '# Lab\n```json\n{"not": 1}\n```'
        )
        for ending in ("\n", "\r\n"):
            system = self.zm("ZM.readSystem(text)", text=text.replace("\n", ending))
            self.assertIn("Keithley_bg_V", system["setterNames"])
            self.assertIn("SR860_0_X", system["getterNames"])
            self.assertEqual(system["limits"]["Keithley_bg_V"], [-5, 5])
            self.assertEqual(system["limits"]["SR860_0_ampl"], [0, float("inf")])
            self.assertEqual(system["arrays"]["andor_0_image"]["shape"], [4, 6])

    # --- sweeps ------------------------------------------------------------

    def test_linear_edits_match_the_setter_widget(self):
        source = random.Random(4)
        for _ in range(60):
            start, end = round(source.uniform(-5, 5), 3), round(source.uniform(-5, 5), 3)
            linear = self.zm("ZM.newLinear(start, end, points)", start=start, end=end, points=source.randint(2, 200))
            widget = LinearSetting(copy.deepcopy(linear))
            self.assertSame(linear, widget.info)
            for _edit in range(8):
                name = source.choice(["start", "end", "mid", "span", "step", "points"])
                value = source.randint(1, 300) if name == "points" else round(source.uniform(-3, 3), 3)
                result = self.zm(
                    "(function (error) { return [error, linear]; })(ZM.editLinear(linear, name, text))",
                    linear=linear, name=name, text=str(value),
                )
                linear = result[1]
                refusals = []
                widget.sig_message.connect(refusals.append)
                getattr(widget, f"{name}_le").setText(str(value))
                getattr(widget, f"{name}_le").editingFinished.emit()
                widget.sig_message.disconnect(refusals.append)
                self.assertEqual(bool(result[0]), bool(refusals), f"{name}={value}")
                self.assertSame(linear, widget.info, f"{name}={value}")
            widget.deleteLater()

    def test_unusable_linear_edits_are_refused_without_a_change(self):
        linear = self.zm("ZM.newLinear(0, 1, 11)")
        for name, text in (
            ("start", "abc"), ("start", ""), ("start", "0x10"), ("points", "0"), ("points", "2.5"),
            ("step", "0"), ("step", "5"),
        ):
            with self.subTest(name=name, text=text):
                error, after = self.zm(
                    "(function (error) { return [error, linear]; })(ZM.editLinear(linear, name, text))",
                    linear=linear, name=name, text=text,
                )
                self.assertTrue(error)
                self.assertEqual(after, linear)

    def test_one_point_sweep_can_be_edited(self):
        linear = self.zm(
            "(function (linear) { ZM.editLinear(linear, 'points', '1'); ZM.editLinear(linear, 'start', '2');"
            " return linear; })(ZM.newLinear(0, 1, 11))"
        )
        self.assertEqual((linear["points"], linear["step"], linear["destinations"]), (1, 0, [2]))

    def test_value_lists_match_the_setter_widget(self):
        widget = ExplicitSetting([])
        self.addCleanup(widget.deleteLater)
        for text in ("1, 2, 3", "1,,2,", "-1.5e-3, .5", "", "7"):
            with self.subTest(text=text):
                self.assertSame(self.zm("ZM.parseValues(text)", text=text)["values"], widget.csv_text_to_array(text))
        self.assertIn("abc", self.zm("ZM.parseValues('1, abc')")["error"])

    def test_setting_arrays_match_zmeter(self):
        destinations = {"A": [1.0, 2.0, 3.0], "B": [10.0], "C": [5.0, 6.0], "D": []}
        for method in (
            "", "A,B,C", "A+B,C", "A+C,B", "a + b , c", "A,B,A", "C+A+B", "A,,B", ",A", "B", "A+D,C", "A+Z,B", "AB,C",
        ):
            with self.subTest(method=method):
                expected = Brakets(method, destinations, personalized_input=bool(method)).output
                self.assertSame(
                    self.zm("ZM.settingArray(method, rows)", method=method, rows=list(destinations.values())), expected
                )

    def test_deleting_a_setter_moves_the_letters_of_the_method(self):
        for method, index, expected in (
            ("A+B,C", 1, "A,B"), ("A+B,C", 0, "A,B"), ("A+B,C", 2, "A+B"), ("B", 1, ""), ("", 0, ""), ("a+c, b", 0, "B,A"),
        ):
            with self.subTest(method=method, index=index):
                self.assertEqual(
                    self.zm("ZM.methodWithoutSetter(method, index)", method=method, index=index), expected
                )

    # --- levels, plots, checks ---------------------------------------------

    def _array_scan(self, *getters_per_level):
        info = read_scan_file(SCAN_FILES[0])
        level = info["levels"]["level0"]
        info["levels"] = {}
        for index, getters in enumerate(getters_per_level):
            info["levels"][f"level{index}"] = {
                **copy.deepcopy(level), "getters": list(getters), "manual_set_before": [], "manual_set_after": []
            }
        info["plots"] = {"line_plots": {}, "image_plots": {}}
        return info

    def _system_arrays(self):
        return {
            channel: {"channel": channel, "axes": list(axes), "shape": list(shape), "units": "counts"}
            for channel, (axes, shape) in SHAPES.items()
        }

    def test_fixed_levels_match_zmeter(self):
        cases = {
            "none": (["X"], ["none"]),
            "spectrum": (["X", "andor_0_spectrum"], ["level0_average_X"]),
            "two of one shape": (["andor_0_spectrum", "andor_0_background"], ["none"]),
            "image": (["andor_0_image", "X"], ["Y"], ["level0_average_X", "level1_average_Y"]),
            "shapes differ": (["andor_0_spectrum", "andor_0_image"], ["none"]),
            "outer level": (["X"], ["andor_0_spectrum", "Y"]),
        }
        update = "(function () { ZM.updateLevels(info, arrays, function (list) { %s return list; }); return info; })()"
        for label, getters in cases.items():
            with self.subTest(label):
                info = self._array_scan(*getters)
                expected = array_levels.sync_fixed_levels(info["levels"], _ArrayCatalog())
                actual = self.zm(update % "", info=self._read(info), arrays=self._system_arrays())
                self._assert_levels(actual["levels"], expected.levels)

                # Removing every array getter again removes the fixed levels.
                cleared = copy.deepcopy(expected.levels)
                cleared["level0"]["getters"] = [g for g in cleared["level0"]["getters"] if g not in SHAPES]
                back = array_levels.sync_fixed_levels(cleared, _ArrayCatalog())
                actual = self.zm(
                    update % "list[0].getters = list[0].getters.filter(function (g) { return !ZM.has(arrays, g); });",
                    info=actual, arrays=self._system_arrays(),
                )
                self._assert_levels(actual["levels"], back.levels)

    def _read(self, info):
        """The editor's own form of a scan dictionary."""
        return self.zm("ZM.readScan(text).info", text=json.dumps(info))

    def _assert_levels(self, actual, expected):
        self.assertEqual(list(actual), list(expected))
        for key, level in expected.items():
            self.assertEqual(actual[key]["getters"] or ["none"], level["getters"], key)
            self.assertEqual(actual[key].get("fixed_axis"), level.get("fixed_axis"), key)
            self.assertSame(
                [setter["destinations"] for setter in actual[key]["setters"].values()],
                [setter["destinations"] for setter in level["setters"].values()], key,
            )

    def test_array_scan_exports_as_zmeter_saves_it(self):
        info = self._array_scan(["X", "andor_0_image"], ["level0_average_X"])
        info["plots"] = {
            "line_plots": {"0": {"x": "level0", "y": "L0G0_X"}, "1": {"x": "level1", "y": "L1G0_level0_average_X"}},
            "image_plots": {"0": {"x": "level0", "y": "level1", "z": "L0G1_andor_0_image"}},
        }
        text = self.zm(
            "(function () { ZM.updateLevels(info, arrays, function (list) { return list; }); return ZM.scanText(info); })()",
            info=self._read(info), arrays=self._system_arrays(),
        )
        exported = read_scan_file(self._write(text))
        self.assertEqual(exported["plots"]["line_plots"], {
            "0": {"x": "level2", "y": "L2G0_X"}, "1": {"x": "level3", "y": "L3G0_level2_average_X"},
        })
        window = self._scan_window(_ArrayCatalog())
        window.load_info(copy.deepcopy(exported), "scan.json")
        payload = window.setting_payload()
        self.assertSame(_comparable(payload), _comparable(exported))

    def test_moving_and_deleting_levels_keeps_plots_and_averages(self):
        info = self._array_scan(["X", "Y"], ["level0_average_Y"], ["none"])
        setter = info["levels"]["level0"]["setters"]["setter0"]["channel"]
        info["plots"] = {
            "line_plots": {"0": {"x": f"L0S0_{setter}", "y": "L0G1_Y"}, "1": {"x": "level1", "y": "L1G0_level0_average_Y"}},
            "image_plots": {"0": {"x": "level0", "y": "level1", "z": "L0G0_X"}},
        }
        change = "(function () { ZM.updateLevels(info, {}, function (list) { %s }); return info; })()"
        info = self._read(info)

        inserted = self.zm(change % "return [ZM.newLevel()].concat(list);", info=info)
        self.assertEqual(inserted["levels"]["level2"]["getters"], ["level1_average_Y"])
        self.assertEqual(inserted["plots"]["line_plots"]["0"], {"x": f"L1S0_{setter}", "y": "L1G1_Y"})
        self.assertEqual(inserted["plots"]["line_plots"]["1"]["y"], "L2G0_level1_average_Y")
        self.assertEqual(inserted["plots"]["image_plots"]["0"], {"x": "level1", "y": "level2", "z": "L1G0_X"})

        swapped = self.zm(change % "return [list[1], list[0], list[2]];", info=info)
        self.assertEqual(swapped["plots"]["image_plots"]["0"], {"x": "level1", "y": "level2", "z": "L1G0_X"})
        self.assertEqual(swapped["plots"]["line_plots"]["0"], {"x": f"L1S0_{setter}", "y": "L1G1_Y"})

        dropped = self.zm(change % "list[0].getters = ['Y']; return list;", info=info)
        self.assertEqual(dropped["plots"]["line_plots"]["0"]["y"], "L0G0_Y")
        problems = [entry["text"] for entry in self.zm("ZM.scanProblems(info, null)", info=dropped)]
        self.assertIn("z L0G0_X does not exist in this scan", problems)

        renamed = self.zm(change % "list[0].setters.setter0.channel = 'other'; return list;", info=info)
        self.assertEqual(renamed["plots"]["line_plots"]["0"]["x"], "L0S0_other")

        removed = self.zm(change % "return list.slice(1);", info=info)
        self.assertEqual(removed["levels"]["level0"]["getters"], [])

    def test_plot_choices_match_zmeter(self):
        for path in SCAN_FILES:
            levels = self.zm("ZM.readScan(text).info.levels", text=path.read_text(encoding="utf-8"))
            with self.subTest(path=path.name):
                line, image = IndividualLinePlotSetting(), IndividualImagePlotSetting()
                for widget in (line, image):
                    self.addCleanup(widget.deleteLater)
                    widget.set_level_info(copy.deepcopy(levels))
                x, y = line.calculate_choices()
                self.assertEqual(self.zm("ZM.lineChoices(ZM.levelList(levels))", levels=levels), {"x": x, "y": y})
                x, y, z = image.calculate_choices()
                self.assertEqual(
                    self.zm("ZM.imageChoices(ZM.levelList(levels))", levels=levels), {"x": x, "y": y, "z": z}
                )

    def test_channel_checks_and_replacement_match_zmeter(self):
        setters, getters = {"default_wait"}, {"sr860_0_X"}
        for path in SCAN_FILES:
            with self.subTest(path=path.name):
                info = read_scan_file(path)
                info["levels"]["level0"]["getters"].append("level3_average_nothing")
                text = json.dumps(info)
                uses = self.zm(
                    "ZM.findUnresolved(ZM.readScan(text).info, {setterNames: setters, getterNames: getters})",
                    text=text, setters={name: True for name in setters}, getters={name: True for name in getters},
                )
                expected = channel_check.find_unresolved(info, setters, getters)
                self.assertEqual([(use["kind"], use["channel"], use["place"]) for use in uses], [tuple(use) for use in expected])

                setter_map = {use.channel: f"new_{i}" for i, use in enumerate(expected) if use.kind == "setter"}
                getter_map = {use.channel: f"got_{i}" for i, use in enumerate(expected) if use.kind == "getter" and "average" not in use.channel}
                replaced = self.zm(
                    "(function (info) { ZM.replaceChannels(info, setters, getters); return ZM.scanPayload(info, true); })"
                    "(ZM.readScan(text).info)", text=text, setters=setter_map, getters=getter_map,
                )
                channel_check.replace_channels(info, setter_map, getter_map)
                self.assertEqual(replaced["plots"], info["plots"])
                for key, level in info["levels"].items():
                    self.assertEqual(replaced["levels"][key]["getters"], [g for g in level["getters"] if g != "none"] or ["none"])
                    self.assertEqual(
                        [s["channel"] for s in replaced["levels"][key]["setters"].values()],
                        [s["channel"] for s in level["setters"].values()],
                    )
                    for name in ("manual_set_before", "manual_set_after"):
                        self.assertSame(replaced["levels"][key][name], level[name])

    def test_sweeps_that_disagree_are_corrected_and_named_like_zmeter(self):
        for change in ({"step": 0.5}, {"mid": 7, "span": 3}, {"destinations": [1, 2]}, {"step": -0.1}, {}):
            with self.subTest(change=change):
                info = read_scan_file(SCAN_FILES[0])
                linear = info["levels"]["level0"]["setters"]["setter0"]["linear_setting"]
                linear.update({"start": 0, "end": 1, "points": 11, "step": 0.1, "mid": 0.5, "span": 1})
                linear["destinations"] = np.linspace(0, 1, 11).tolist()
                linear.update(change)
                text = json.dumps(info)
                read = self.zm("ZM.readScan(text)", text=text)
                expected = json.loads(text)
                notes = unpack_recipe(expected)
                self.assertEqual(len(notes), 1 if change and change != {"step": -0.1} else 0)
                # ZMeter also names the channel.
                channel = expected["levels"]["level0"]["setters"]["setter0"]["channel"]
                self.assertEqual(read["notes"], [note.replace(f" ({channel})", "") for note in notes])
                self.assertSame(
                    read["info"]["levels"]["level0"]["setters"]["setter0"]["linear_setting"],
                    expected["levels"]["level0"]["setters"]["setter0"]["linear_setting"],
                )

    def test_an_impossible_number_of_points_is_refused_like_zmeter(self):
        for points in (None, 0, 2.5, 10**9):
            with self.subTest(points=points):
                info = json.loads(SCAN_FILES[0].read_text(encoding="utf-8"))
                linear = info["levels"]["level0"]["setters"]["setter0"]["linear_setting"]
                linear["points"] = points
                if points is None:
                    del linear["points"]
                with self.assertRaisesRegex(RuntimeError, "cannot be a sweep with"):
                    self._read(info)
                unpack_recipe(info)
                self.assertIsNotNone(scan_file_problem(info))

    def test_level_checks_and_point_totals_match_zmeter(self):
        base = json.loads(SCAN_FILES[0].read_text(encoding="utf-8"))
        no_channel, no_points = copy.deepcopy(base), copy.deepcopy(base)
        no_channel["levels"]["level0"]["setters"]["setter0"]["channel"] = "none"
        no_points["levels"]["level1"]["setters"]["setter0"].update({"explicit": True, "explicit_setting": []})
        scans = [json.loads(path.read_text(encoding="utf-8")) for path in SCAN_FILES]
        for info in (no_channel, no_points, *scans):
            with self.subTest(name=info["name"]):
                payload = self.zm("ZM.scanPayload(ZM.readScan(text).info, true)", text=json.dumps(info))
                unpack_recipe(payload)
                problems = self.zm("ZM.levelProblems(ZM.readScan(text).info)", text=json.dumps(info))
                self.assertEqual([tuple(entry) for entry in problems], channel_check.level_problems(payload))
                if problems:
                    continue
                for level in payload["levels"].values():
                    level["setting_array"] = np.array(level["setting_array"], dtype=float)
                logic = ScanLogic()
                with redirect_stdout(io.StringIO()):
                    logic.initialize_scan_data(payload)
                self.assertEqual(self.zm("ZM.totalPoints(ZM.readScan(text).info)", text=json.dumps(info)), logic.total_points)

    def test_values_outside_the_scan_range_are_listed(self):
        info = self._read(self._array_scan(["X"]))
        channel = info["levels"]["level0"]["setters"]["setter0"]["channel"]
        info["levels"]["level0"]["manual_set_after"] = [{channel: 9}]
        system = {"setterNames": {channel: True}, "getterNames": {"X": True}, "limits": {channel: [-0.02, 0.02]}, "arrays": {}}
        problems = self.zm("ZM.scanProblems(info, system)", info=info, system=system)
        self.assertEqual([entry["place"] for entry in problems], ["level0 setter A", "level0 manual set after"])
        self.assertIn("outside the scan range [-0.02, 0.02]", problems[0]["text"])
        problems = self.zm(
            "ZM.manualSetProblems({channel: channel, value: 0.01}, system)", channel=channel, system=system
        )
        self.assertEqual(problems, [])

    def test_time_estimate_adds_waits_once_per_point_or_level(self):
        info = self._read(self._array_scan(["X"], []))
        for index, (settle, start) in enumerate(((0.5, 2), (7, 3))):
            info["levels"][f"level{index}"].update({"settle_time": settle, "start_wait_time": start})
        points = info["levels"]["level0"]["setters"]["setter0"]["linear_setting"]["points"]
        # The outer level records nothing, so its settle time is not used.
        expected = points * (points * (0.1 + 0.5) + 2 + 0.1) + 3
        self.assertAlmostEqual(self.zm("ZM.estimateSeconds(info, 0.1)", info=info), expected)

    # --- the page ----------------------------------------------------------

    def test_page_is_one_file_without_network_access(self):
        text = PAGE.read_text(encoding="utf-8")
        self.assertIn("default-src 'none'", text)
        self.assertNotRegex(text, r"<(script|img|link)[^>]*\b(src|href)=")
        self.assertNotRegex(text, r"\b(fetch|XMLHttpRequest|WebSocket|innerHTML|eval)\b")
        self.assertEqual(
            sorted(set(re.findall(r"https?://[^\s\"']+", text))), ["http://www.w3.org/2000/svg"]
        )


if __name__ == "__main__":
    unittest.main()
