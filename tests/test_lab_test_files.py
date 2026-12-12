"""The lab PC scan test files (``tests/lab_test/``) against ZMeter's own code.

The folder holds what the operator loads on the lab PC: a device list, an
artificial channel preset, two scans, a queue and an optional Shift
Compensation set with its queue (``tests/lab_test/README.md``). These tests keep
the files loadable and inside their ranges, and run every scan against a
simulated bench, so that a code change that breaks the lab test is caught
before the lab.

No hardware: channel names are checked by reading driver source text, and the
simulated bench is a dictionary of values.
"""

import copy
import importlib.util
import io
import json
import math
import os
import re
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock

import numpy as np

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PyQt6 import QtWidgets

from core.artificial_channel_2d_main import ArtificialChannel2D
from core.artificial_channel_logic import ArtificialChannelLogic
from core.channel_check import catalog_names, find_unresolved, level_problems
from core.channel_value_record import ChannelValueRecord
from core.device_management.registry import build_default_registry
from core.queue_files import read_queue
from core.scan import Scan, read_scan_file
from core.scan_info import ScanInfo
from core.scan_logic import ScanLogic
from core.shift_compensation.logic import SOURCE_GROUP, TARGET_GROUP, ShiftCompensationLogic
from core.shift_compensation.persistence import load_set
from tests.test_scan_persistence import _PersistenceMainWindow
from zcore.device_config import dumps_device_config, load_device_config

REPO = Path(__file__).resolve().parents[1]
LAB_TEST = REPO / "tests" / "lab_test"

_spec = importlib.util.spec_from_file_location("lab_test_make_files", LAB_TEST / "make_files.py")
make_files = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(make_files)

DEFAULT_SETTERS = ("wait", "count", "slack_notification")
AVERAGE = re.compile(r"^level\d+_average_")


def device_list():
    drivers = build_default_registry().device_config_drivers()
    return load_device_config(LAB_TEST / "device_config.json", drivers)


def preset():
    return json.loads((LAB_TEST / "artificial_nE.json").read_text(encoding="utf-8"))


def catalogs(config, *, compensated=False):
    """``(setters, getters)`` as the main window publishes them to scans after
    the device list, the artificial preset and (optionally) the Shift
    Compensation set are loaded."""
    setters = {entry.name: list(entry.scan_channels.control) for entry in config.devices}
    getters = {entry.name: list(entry.scan_channels.readout) for entry in config.devices}
    setters["default"] = list(DEFAULT_SETTERS)
    artificial = list(preset()["artificial_channels"].values())
    setters["artificial_channel"] = artificial
    getters["artificial_channel"] = list(artificial)
    if compensated:
        mappings = load_set(LAB_TEST / "shift_compensation_set.json")
        setters[SOURCE_GROUP] = sorted({m.source_set for m in mappings})
        getters[SOURCE_GROUP] = sorted({m.source_set for m in mappings})
        setters[TARGET_GROUP] = sorted({m.target_set for m in mappings})
        getters[TARGET_GROUP] = sorted({m.target_set for m in mappings})
    return setters, getters


def scan_ranges(config):
    """``{full channel name: (low, high)}`` of the device list."""
    return {
        f"{entry.name}_{channel}": (rng.low, rng.high)
        for entry in config.devices
        for channel, rng in entry.scan_ranges.items()
    }


def single_scans():
    return sorted((LAB_TEST / "scans").glob("*.json"))


def scan_writes(info):
    """Every ``(channel, value)`` a scan file writes: its setting arrays and
    its manual sets."""
    for level in info["levels"].values():
        array = np.asarray(level["setting_array"], dtype=float)
        for setter, row in zip(level["setters"].values(), array):
            for value in row[~np.isnan(row)]:
                yield setter["channel"], float(value)
        for key in ("manual_set_before", "manual_set_after"):
            for entry in level[key]:
                for channel, value in entry.items():
                    yield channel, float(value)


class FolderTests(unittest.TestCase):
    def test_the_folder_is_what_make_files_writes(self):
        self.assertEqual(
            make_files.differences(),
            [],
            "tests/lab_test differs from tests/lab_test/make_files.py; run it and commit the result",
        )

    def test_make_files_writes_the_same_folder_again_and_removes_left_over_files(self):
        with tempfile.TemporaryDirectory(prefix="zmeter_lab_test_") as folder:
            make_files.write_files(folder)
            self.assertEqual(make_files.differences(folder), [])
            stale = Path(folder) / "queue" / "99_old_scan.json"
            stale.write_text("{}", encoding="utf-8")
            self.assertEqual(make_files.differences(folder), ["queue/99_old_scan.json"])
            make_files.write_files(folder)
            self.assertFalse(stale.exists())


class DeviceListTests(unittest.TestCase):
    def setUp(self):
        self.config = device_list()

    def test_it_loads_without_a_bad_entry_and_is_saved_unchanged(self):
        self.assertEqual(self.config.problems, ())
        self.assertEqual(
            [(entry.name, entry.driver) for entry in self.config.devices],
            [
                ("keithley24xx_tg", "keithley24xx"),
                ("keithley24xx_bg", "keithley24xx"),
                ("sr860_0", "sr860"),
                ("sr830_1", "sr830"),
                ("sr830_2", "sr830"),
                ("k10cr1_0", "k10cr1"),
                ("nidaq_0", "nidaq"),
            ],
        )
        # The addresses belong to the lab PC.
        self.assertEqual({entry.address for entry in self.config.devices}, {""})
        # ZMeter's own save writes the same text, so loading and saving the
        # list in the Device Manager does not reformat it.
        self.assertEqual(
            dumps_device_config(self.config),
            (LAB_TEST / "device_config.json").read_text(encoding="utf-8"),
        )

    def test_every_ticked_channel_exists_on_its_driver(self):
        for entry in self.config.devices:
            source = (REPO / "devices" / entry.driver / f"{entry.driver}_logic.py").read_text(
                encoding="utf-8", errors="ignore"
            )
            for name in entry.scan_channels.control:
                with self.subTest(device=entry.name, control=name):
                    # A control takes exactly one value.
                    self.assertRegex(source, rf"def set_{re.escape(name)}\(self,\s*\w+(=\w+)?\)")
            for name in entry.scan_channels.readout:
                with self.subTest(device=entry.name, readout=name):
                    self.assertRegex(source, rf"def get_{re.escape(name)}\(self\)")

    def test_every_control_has_a_scan_range_and_the_lock_ins_are_read_only(self):
        for entry in self.config.devices:
            self.assertEqual(sorted(entry.scan_ranges), sorted(entry.scan_channels.control), entry.name)
            for rng in entry.scan_ranges.values():
                self.assertIsNotNone(rng.low)
                self.assertIsNotNone(rng.high)
        for name in ("sr860_0", "sr830_1", "sr830_2"):
            self.assertEqual(self.config.entry(name).scan_channels.control, ())


class PresetTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])

    def test_the_artificial_window_loads_the_preset_as_tg_n_plus_e_and_bg_n_minus_e(self):
        config = device_list()
        setters, _getters = catalogs(config)
        data = preset()
        originals = (data["original_channels"]["x"], data["original_channels"]["y"])
        with redirect_stdout(io.StringIO()):
            # The state before the preset: other names, wide limits.
            logic = ArtificialChannelLogic(
                write_channel=lambda _value, _channel: None,
                read_channel=lambda _channel: 0.0,
                original_channel_x_name="nidaq_0_AO0",
                original_channel_y_name="nidaq_0_AO1",
                artificial_channel_x_name="x",
                artificial_channel_y_name="y",
                original_channel_x_limits=(-5.0, 5.0),
                original_channel_y_limits=(-5.0, 5.0),
            )
            window = ArtificialChannel2D(logic, setters)
            self.addCleanup(window.deleteLater)
            path = str(LAB_TEST / "artificial_nE.json")
            with mock.patch.object(
                QtWidgets.QFileDialog, "getOpenFileName", return_value=(path, "")
            ):
                window._on_load_config_clicked()

        # Load applies the preset; no second button is needed.
        self.assertEqual(logic.original_channels, originals)
        self.assertEqual(logic.artificial_channels, ("n", "E"))
        for n, e in ((0.0, 0.0), (0.05, 0.0), (0.0, 0.05), (-0.03, 0.02)):
            tg, bg = logic._artificial_to_original_coordinate(n, e)
            self.assertAlmostEqual(tg, n + e)
            self.assertAlmostEqual(bg, n - e)
        # The gate limits are the scan ranges of the device list, and the
        # window's boxes (2 decimals) did not round them.
        ranges = scan_ranges(config)
        for channel in originals:
            self.assertEqual(logic.original_channel_limits[channel], ranges[channel])
        self.assertEqual(logic.artificial_channel_limits["n"], (-0.1, 0.1))
        self.assertEqual(logic.artificial_channel_limits["E"], (-0.1, 0.1))

    def test_the_shift_compensation_set_loads_with_both_mappings_active(self):
        setters, getters = catalogs(device_list())
        logic = ShiftCompensationLogic(
            write_channel=lambda _value, _channel: True,
            read_channel=lambda _channel: 0.0,
            value_record=ChannelValueRecord(),
        )
        logic.set_available_channels(catalog_names(setters), catalog_names(getters))
        messages = logic.load_mappings(load_set(LAB_TEST / "shift_compensation_set.json"))
        self.assertEqual(messages, [])
        mappings = logic.mappings()
        self.assertEqual([m.active for m in mappings], [True, True])
        self.assertEqual([m.source_set for m in mappings], ["k10cr1_0_angle"] * 2)
        self.assertEqual([m.target_set for m in mappings], ["nidaq_0_AO0", "nidaq_0_AO1"])
        # 2 deg of the waveplate moves each output by 0.1 V.
        self.assertAlmostEqual(mappings[0].correction(0.0, 2.0), 0.1)
        self.assertAlmostEqual(mappings[1].correction(0.0, 2.0), -0.1)


class ScanFileTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])
        cls.config = device_list()
        cls.ranges = scan_ranges(cls.config)

    def _all_scans(self):
        """``(label, info, path, compensated)`` of every scan file."""
        for path in single_scans():
            yield f"scans/{path.name}", read_scan_file(path), path, False
        for folder, compensated in (("queue", False), ("queue_shift_compensation", True)):
            for item in read_queue(LAB_TEST / folder):
                if "scan" in item:
                    path = Path(item["path"])
                    yield f"{folder}/{path.name}", item["scan"], path, compensated

    def _check_write(self, channel, value, label):
        if channel in self.ranges:
            low, high = self.ranges[channel]
            self.assertTrue(low <= value <= high, f"{label}: {channel}={value} outside [{low}, {high}]")
        elif channel.startswith(f"{TARGET_GROUP}_"):
            # The correction of the test set is at most 0.1 V on top.
            low, high = self.ranges[channel[len(TARGET_GROUP) + 1:]]
            self.assertTrue(low + 0.1 <= value <= high - 0.1, f"{label}: {channel}={value}")
        elif channel.startswith("artificial_channel_"):
            # Inside the artificial range; single points past the gate limit
            # are refused by the artificial channel (the corner map needs them).
            self.assertLessEqual(abs(value), 0.1, f"{label}: {channel}={value}")
        else:
            self.assertTrue(channel.startswith("default_"), f"{label}: {channel} has no scan range")

    def test_the_two_single_scans_and_both_queues_are_complete(self):
        self.assertEqual(
            [path.name for path in single_scans()],
            ["1_transport_dual_gate_map.json", "2_shg_polar_parallel_series.json"],
        )
        queue = read_queue(LAB_TEST / "queue")
        self.assertEqual(sum("scan" in item for item in queue), 14)
        self.assertEqual(sum("manual_set" in item for item in queue), 7)
        # The queue ends by setting everything it moved back to 0.
        self.assertEqual(
            [item["manual_set"] for item in queue[-5:]],
            [
                {"channel": "keithley24xx_tg_ramp_source_voltage", "value": 0.0},
                {"channel": "keithley24xx_bg_ramp_source_voltage", "value": 0.0},
                {"channel": "nidaq_0_AO0", "value": 0.0},
                {"channel": "nidaq_0_AO1", "value": 0.0},
                {"channel": "k10cr1_0_angle", "value": 0.0},
            ],
        )
        shift_queue = read_queue(LAB_TEST / "queue_shift_compensation")
        self.assertEqual(sum("scan" in item for item in shift_queue), 1)

    def test_every_channel_is_offered_by_the_test_devices(self):
        for label, info, _path, compensated in self._all_scans():
            setters, getters = catalogs(self.config, compensated=compensated)
            with self.subTest(label):
                self.assertEqual(
                    find_unresolved(info, catalog_names(setters), catalog_names(getters)), []
                )
                self.assertEqual(level_problems(info), [])
        setter_names = catalog_names(catalogs(self.config)[0])
        for folder in ("queue", "queue_shift_compensation"):
            for item in read_queue(LAB_TEST / folder):
                if "manual_set" in item:
                    self.assertIn(item["manual_set"]["channel"], setter_names)

    def test_every_written_value_is_inside_the_test_range(self):
        for label, info, _path, _compensated in self._all_scans():
            for channel, value in scan_writes(info):
                self._check_write(channel, value, label)
        for folder in ("queue", "queue_shift_compensation"):
            for item in read_queue(LAB_TEST / folder):
                if "manual_set" in item:
                    manual = item["manual_set"]
                    self._check_write(manual["channel"], manual["value"], folder)

    def test_a_scan_window_loads_every_file_with_its_plots_on_one_page(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory(prefix="zmeter_lab_test_")))
        expected_plots = {
            "labtest_transport_dual_gate_map": (1, 4),
            "labtest_shg_polar_parallel_series": (4, 0),
            "labtest_galvo_map_vs_waveplate": (1, 3),
            "labtest_linecut_vs_nE": (2, 1),
            "labtest_nlh_n_sweep": (8, 0),
            "labtest_nE_map_limit_corners": (0, 2),
            "labtest_shift_compensated_galvo_map": (0, 3),
        }
        for label, info, path, compensated in self._all_scans():
            if "quick_start" in label and not label.endswith("_01.json"):
                continue  # ten copies of one scan
            setters, getters = catalogs(self.config, compensated=compensated)
            main_window = _PersistenceMainWindow(root)
            blank = copy.deepcopy(ScanInfo)
            blank["plots"] = {"line_plots": {}, "image_plots": {}}
            scan = Scan(
                name="probe",
                info=blank,
                setter_equipment_info=setters,
                getter_equipment_info=getters,
                main_window=main_window,
            )
            # The smallest layout: a file whose layout was not applied would
            # spread its plots over several pages.
            scan.PlotsPerPage.setCurrentIndex(scan.PlotsPerPage.findText("2x1"))
            try:
                with self.subTest(label):
                    scan.load_info(copy.deepcopy(info), str(path))
                    self.assertEqual(scan.lineEdit.text(), info["name"])
                    self.assertEqual(scan.PlotsPerPage.currentText(), info["plots_per_page"])
                    pages = [page.plots_layout.count() for page in scan.graphing_plots]
                    plot_count = len(info["plots"]["line_plots"]) + len(info["plots"]["image_plots"])
                    self.assertEqual(pages, [plot_count, 0, 0])
                    self.assertIn("Lab PC scan test", scan.comments_textEdit.toPlainText())
                    saved = scan.setting_payload()
                    self.assertEqual(saved["plots"], info["plots"])
                    self.assertEqual(saved["plots_per_page"], info["plots_per_page"])
                    plots = (len(saved["plots"]["line_plots"]), len(saved["plots"]["image_plots"]))
                    self.assertEqual(plots, expected_plots.get(info["name"], (1, 0)))
                    for key, level in info["levels"].items():
                        np.testing.assert_allclose(
                            np.asarray(saved["levels"][key]["setting_array"], dtype=float),
                            np.asarray(level["setting_array"], dtype=float),
                        )
                        self.assertEqual(saved["levels"][key]["getters"], level["getters"])
                        self.assertEqual(
                            saved["levels"][key]["setting_method"], level["setting_method"]
                        )
            finally:
                scan.close()
                scan.deleteLater()
                main_window.deleteLater()
                self.app.processEvents()


class _Bench:
    """The seven test devices as plain values, behind the real artificial
    channel and Shift Compensation logic. A Keithley reads back the voltage it
    sources, the DAQ and the waveplate read back what was written, and the
    lock-ins, the current, AI0 and the counter read 0 (no sample)."""

    def __init__(self):
        config = device_list()
        self.ranges = scan_ranges(config)
        self.equips = {entry.name: object() for entry in config.devices}
        self.source = {"keithley24xx_tg": 0.0, "keithley24xx_bg": 0.0}
        self.values = {"k10cr1_0_angle": 0.0, "nidaq_0_AO0": 0.0, "nidaq_0_AO1": 0.0}
        self.outside = []
        self.waited = []
        self.channel_value_record = ChannelValueRecord()

        data = preset()
        self.artificial_channel_logic = ArtificialChannelLogic(
            write_channel=self.write_info,
            read_channel=self.read_info,
            original_channel_x_name=data["original_channels"]["x"],
            original_channel_y_name=data["original_channels"]["y"],
            artificial_channel_x_name=data["artificial_channels"]["x"],
            artificial_channel_y_name=data["artificial_channels"]["y"],
            coordinate_pairs=data["coordinate_pairs"],
            original_channel_x_limits=data["original_channel_limits"]["x"],
            original_channel_y_limits=data["original_channel_limits"]["y"],
        )
        self.artificial_channel_logic.RAMP_INTER_STEP_DELAY_S = 0.0

        self.shift_compensation_logic = ShiftCompensationLogic(
            write_channel=self.write_info,
            read_channel=self.read_info,
            value_record=self.channel_value_record,
        )
        setters, getters = catalogs(config)
        self.shift_compensation_logic.set_available_channels(
            catalog_names(setters), catalog_names(getters)
        )

        # The scan engine takes a channel service from phase 2 PR 12 on and
        # the main window before it; this file works with either.
        try:
            from tests.fake_channel_service import COMPENSATED_GROUPS, FakeChannelService
        except ImportError:
            self.channel_service = None
        else:
            self.channel_service = FakeChannelService(
                (*self.equips, "default", "artificial_channel", *COMPENSATED_GROUPS),
                self._device_write,
                self._device_read,
                artificial=self.artificial_channel_logic,
                record=self.channel_value_record,
            )

    def load_shift_compensation_set(self):
        return self.shift_compensation_logic.load_mappings(
            load_set(LAB_TEST / "shift_compensation_set.json")
        )

    def scan_logic(self):
        if self.channel_service is not None:
            return ScanLogic(channels=self.channel_service)
        return ScanLogic(main_window=self)

    # MainWindow.write_info / read_info stand-ins -------------------------
    def write_info(self, value, channel):
        if self.channel_service is not None:
            return self.channel_service.write(channel, value).written
        if math.isnan(float(value)):
            return False
        written = self._device_write(value, channel)
        if written:
            self.channel_value_record.record_write(channel, value)
        return written

    def read_info(self, channel):
        if self.channel_service is not None:
            return self.channel_service.read(channel)
        value = self._device_read(channel)
        self.channel_value_record.record_read(channel, value)
        return value

    # the devices -----------------------------------------------------------
    def _device_write(self, value, channel):
        value = float(value)
        logic = self.shift_compensation_logic
        if channel.startswith("artificial_channel_"):
            self.artificial_channel_logic.set_channel_value(
                channel[len("artificial_channel_"):], value
            )
            return True
        if channel.startswith(f"{SOURCE_GROUP}_"):
            return logic.write_source(channel[len(SOURCE_GROUP) + 1:], value)
        if channel.startswith(f"{TARGET_GROUP}_"):
            return logic.write_target(channel[len(TARGET_GROUP) + 1:], value)
        if channel == "default_wait":
            self.waited.append(value)
            return True
        if channel == "default_count":
            return True
        low, high = self.ranges[channel]  # KeyError: a write without a scan range
        if not low <= value <= high:
            self.outside.append((channel, value))
            return False
        for name in self.source:
            if channel in (f"{name}_direct_source_voltage", f"{name}_ramp_source_voltage"):
                self.source[name] = value
                return True
        self.values[channel] = value
        return True

    def _device_read(self, channel):
        logic = self.shift_compensation_logic
        if channel.startswith(f"{SOURCE_GROUP}_"):
            return logic.read_source(channel[len(SOURCE_GROUP) + 1:])
        if channel.startswith(f"{TARGET_GROUP}_"):
            return logic.read_target(channel[len(TARGET_GROUP) + 1:])
        for name, value in self.source.items():
            if channel == f"{name}_voltage":
                return value
        if channel in self.values:
            return self.values[channel]
        if not any(channel.startswith(f"{name}_") for name in self.equips):
            raise KeyError(channel)
        return 0.0

    def outputs(self):
        return {**self.source, **self.values}


def run_scan(bench, info):
    """Run one scan file on the bench without its waits; returns
    ``{getter: data array}`` per level."""
    info = copy.deepcopy(info)
    for level in info["levels"].values():
        level["settle_time"] = 0.0
        level["start_wait_time"] = 0.0
        # The scan window hands the engine arrays.
        level["setting_array"] = np.asarray(level["setting_array"], dtype=float)
    logic = bench.scan_logic()
    logic.initialize_scan_data(info)
    # As ScanLogic.scan() does before the first point.
    bench.artificial_channel_logic.reset_skip_next_scan_read()
    with redirect_stdout(io.StringIO()):
        logic.looping(logic.max_level)
    bench.artificial_channel_logic.reset_skip_next_scan_read()
    data = []
    for index in range(len(info["levels"])):
        getters = info["levels"][f"level{index}"]["getters"]
        data.append(
            {
                getter: np.array(logic.level_data_arrays[index][position])
                for position, getter in enumerate(getters)
                if getter != "none"
            }
        )
    return data


def targets(info, level, setter=0):
    return np.asarray(info["levels"][f"level{level}"]["setting_array"][setter], dtype=float)


class SimulatedRunTests(unittest.TestCase):
    """The whole lab test in the order of ``tests/lab_test/README.md``, on the
    simulated bench: what each scan should show on the real instruments."""

    @classmethod
    def setUpClass(cls):
        cls.app = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])

    def setUp(self):
        with redirect_stdout(io.StringIO()):
            self.bench = _Bench()
        self.zero = {name: 0.0 for name in self.bench.outputs()}

    def _queue_scans(self, folder):
        """Run a queue in order; returns ``{scan name: data}``."""
        results = {}
        for item in read_queue(LAB_TEST / folder):
            if "manual_set" in item:
                manual = item["manual_set"]
                with redirect_stdout(io.StringIO()):
                    self.assertTrue(self.bench.write_info(manual["value"], manual["channel"]))
            else:
                results[item["scan"]["name"]] = (item["scan"], run_scan(self.bench, item["scan"]))
        return results

    def test_single_scan_1_maps_both_gates(self):
        info = read_scan_file(LAB_TEST / "scans" / "1_transport_dual_gate_map.json")
        (level0, _level1) = run_scan(self.bench, info)
        bg, tg = targets(info, 0), targets(info, 1)
        self.assertEqual(level0["keithley24xx_bg_voltage"].shape, (6, 11))
        np.testing.assert_allclose(level0["keithley24xx_bg_voltage"], np.tile(bg, (6, 1)))
        np.testing.assert_allclose(level0["keithley24xx_tg_voltage"], np.tile(tg[:, None], (1, 11)))
        self.assertEqual(len(level0), 10)
        self.assertFalse(any(np.isnan(array).any() for array in level0.values()))
        self.assertEqual(self.bench.outputs(), self.zero)
        self.assertEqual(self.bench.outside, [])

    def test_single_scan_2_moves_two_setters_together_and_then_the_third(self):
        info = read_scan_file(LAB_TEST / "scans" / "2_shg_polar_parallel_series.json")
        (level0,) = run_scan(self.bench, info)
        np.testing.assert_allclose(
            level0["k10cr1_0_angle"], [0, 0.5, 1, 1.5, 2, 2, 2, 2, 2, 2]
        )
        np.testing.assert_allclose(
            level0["nidaq_0_AO0"], [0, 0.1, 0.2, 0.3, 0.4, 0.4, 0.4, 0.4, 0.4, 0.4]
        )
        np.testing.assert_allclose(
            level0["nidaq_0_AO1"], [0, 0, 0, 0, 0, 0, 0.1, 0.2, 0.3, 0.4], atol=1e-12
        )
        self.assertEqual(self.bench.outputs(), self.zero)
        self.assertEqual(self.bench.outside, [])

    def test_the_queue_runs_to_the_end_with_the_expected_data(self):
        results = self._queue_scans("queue")
        self.assertEqual(len(results), 14)
        self.assertEqual(self.bench.waited, [2.0])

        info, (level0, level1, _level2) = results["labtest_galvo_map_vs_waveplate"]
        self.assertEqual(level0["sr860_0_X"].shape, (2, 11, 21))
        self.assertEqual(level1["level0_average_sr860_0_X"].shape, (2, 11))
        self.assertFalse(np.isnan(level1["level0_average_sr860_0_X"]).any())

        info, (level0, level1) = results["labtest_linecut_vs_nE"]
        n, e = targets(info, 1, 0), targets(info, 1, 1)
        self.assertEqual(level0["sr860_0_X"].shape, (5, 11))
        np.testing.assert_allclose(level1["keithley24xx_tg_voltage"], n + e, atol=1e-12)
        np.testing.assert_allclose(level1["keithley24xx_bg_voltage"], n - e, atol=1e-12)

        info, (level0,) = results["labtest_nlh_n_sweep"]
        n = targets(info, 0)
        self.assertEqual(len(level0), 16)
        np.testing.assert_allclose(level0["keithley24xx_tg_voltage"], n, atol=1e-12)
        np.testing.assert_allclose(level0["keithley24xx_bg_voltage"], n, atol=1e-12)

        info, (level0, _level1) = results["labtest_nE_map_limit_corners"]
        n, e = np.meshgrid(targets(info, 0), targets(info, 1))
        inside = (np.abs(n + e) <= 0.1 + 1e-12) & (np.abs(n - e) <= 0.1 + 1e-12)
        self.assertEqual(int(inside.sum()), 13)
        tg = level0["keithley24xx_tg_voltage"]
        bg = level0["keithley24xx_bg_voltage"]
        # A diamond: measured inside the gate limit, blank outside.
        np.testing.assert_array_equal(~np.isnan(tg), inside)
        np.testing.assert_allclose(tg[inside], (n + e)[inside], atol=1e-12)
        np.testing.assert_allclose(bg[inside], (n - e)[inside], atol=1e-12)

        for number in range(1, 11):
            _info, (level0,) = results[f"labtest_quick_start_{number:02d}"]
            self.assertEqual(len(level0), 7)
            for array in level0.values():
                self.assertEqual(array.shape, (3,))
                self.assertFalse(np.isnan(array).any())

        # Nothing was written past a scan range, and everything ends at 0.
        self.assertEqual(self.bench.outside, [])
        self.assertEqual(self.bench.outputs(), self.zero)

    def test_the_shift_compensation_queue_shifts_the_outputs_with_the_waveplate(self):
        self.assertEqual(self.bench.load_shift_compensation_set(), [])
        results = self._queue_scans("queue_shift_compensation")
        info, (level0, _level1, _level2) = results["labtest_shift_compensated_galvo_map"]
        ao0, ao1 = level0["nidaq_0_AO0"], level0["nidaq_0_AO1"]
        self.assertEqual(ao0.shape, (2, 11, 11))
        requested_0 = np.tile(targets(info, 0), (11, 1))
        requested_1 = np.tile(targets(info, 1)[:, None], (1, 11))
        # Waveplate at 0 deg: the outputs are the requested values.
        np.testing.assert_allclose(ao0[0], requested_0, atol=1e-9)
        np.testing.assert_allclose(ao1[0], requested_1, atol=1e-9)
        # Waveplate at 2 deg: AO0 is 0.1 V higher and AO1 0.1 V lower.
        np.testing.assert_allclose(ao0[1], requested_0 + 0.1, atol=1e-9)
        np.testing.assert_allclose(ao1[1], requested_1 - 0.1, atol=1e-9)
        self.assertEqual(self.bench.outside, [])
        self.assertEqual(self.bench.outputs(), self.zero)


if __name__ == "__main__":
    unittest.main()
