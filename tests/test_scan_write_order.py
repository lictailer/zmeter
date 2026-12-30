"""Recorded write-order cases of the scan engine (phase 2 PR 10, ADR 006).

Each case runs a scan through the real scan engine of today's code on a real
``MainWindow`` (Device Manager start, offscreen Qt) over three simulated
``mock_device`` instruments, and records

* each instrument's ordered commands (its simulator's command log: every
  ``SET_CHANNEL`` with its value and every ``GET_CHANNEL`` with its reading),
* the scan's data arrays, and
* the scan error, if any.

The recording was made on the code before phase 2 PR 11 and is stored in
``tests/fixtures/write_order/``. PRs 11 to 17 move the scan write path out of
the main window; every case must give the identical record after each of them.
A case that pins a known quirk says so in its docstring (ADR 006, section 8).

Commands of different instruments run in parallel, so only the order within
each instrument is recorded. Readings carry seeded simulator noise; every
simulator is reseeded before the scan.

Re-record (only on purpose, when a later PR changes behavior deliberately):

    ZMETER_RECORD_WRITE_ORDER=1 python -B -m unittest tests.test_scan_write_order

Simulated instruments only; no hardware.
"""

from __future__ import annotations

import collections
import io
import json
import math
import os
import re
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import numpy as np
from PyQt6 import QtWidgets

from core.array_levels import sync_fixed_levels
from core.scan_logic import ScanLogic
from core.scan_info import ScanInfo
from core.shared_runtime import RuntimeServices
from tests.device_config_fixture import (
    create_device_manager_start,
    create_main_window,
    write_test_json_config,
)

FIXTURE_DIR = Path(__file__).resolve().parent / "fixtures" / "write_order"
RECORD = os.environ.get("ZMETER_RECORD_WRITE_ORDER") == "1"
SEED = 12345
DEVICES = ("mock_device_1", "mock_device_2", "mock_device_3")
# mock_device_3 channel_A has a scan range, so writes outside it are refused.
DEVICE_ENTRIES = (
    {"name": "mock_device_1", "driver": "mock_device", "address": "MOCK::1"},
    {"name": "mock_device_2", "driver": "mock_device", "address": "MOCK::2"},
    {
        "name": "mock_device_3",
        "driver": "mock_device",
        "address": "MOCK::3",
        "scan_ranges": {"channel_A": [-1.0, 1.0]},
    },
)
# Artificial channels n and E over these two original channels. The main
# window's original-channel limits are (-1, 1).
ORIGINAL_X = "mock_device_1_channel_A"
ORIGINAL_Y = "mock_device_2_channel_B"
# Shift Compensation: source mock_device_1 channel_B, target mock_device_2
# channel_A, a cosine shift fitted from points.
COMP_SOURCE = "mock_device_1_channel_B"
COMP_TARGET = "mock_device_2_channel_A"
COMP_PERIOD = 36.0
_LOG_PREFIX = re.compile(r"^\d+ \d\d:\d\d:\d\d\.\d+ ")


def make_scan_logic(window):
    """The scan engine as the scan window builds it."""
    return ScanLogic(channels=window.channel_service)


def level(setters, values, getters=(), *, before=(), after=()):
    values = np.array(values, dtype=float)
    if values.ndim == 1:
        values = values[np.newaxis, :]
    return {
        "setters": {f"setter{index}": {"channel": channel} for index, channel in enumerate(setters)},
        "getters": list(getters),
        "setting_array": values,
        "settle_time": 0.0,
        "start_wait_time": 0.0,
        "manual_set_before": [dict(item) for item in before],
        "manual_set_after": [dict(item) for item in after],
    }


def comp_shift(x):
    return 0.1 * np.cos(2 * np.pi * np.asarray(x, dtype=float) / COMP_PERIOD)


# Numbers in the commands and the data are compared with a tolerance: the
# last bits of a float differ between platforms' math libraries (a Shift
# Compensation correction near zero, cos() on Windows vs Linux), while a
# changed write or read changes far more than that.
REL_TOL = 1e-9
ABS_TOL = 1e-12
_NUMBER = re.compile(r"[-+]?(?:\d+\.?\d*|\.\d+)(?:[eE][-+]?\d+)?")


def _close(actual, expected):
    return math.isclose(actual, expected, rel_tol=REL_TOL, abs_tol=ABS_TOL)


def _same_command(actual, expected):
    """True when two command log entries match, numbers within tolerance."""
    if _NUMBER.sub("#", actual) != _NUMBER.sub("#", expected):
        return False
    numbers = zip(_NUMBER.findall(actual), _NUMBER.findall(expected))
    return all(_close(float(a), float(e)) for a, e in numbers)


def _same_data(actual, expected):
    """True when two encoded data trees match, numbers within tolerance."""
    if isinstance(actual, list) and isinstance(expected, list):
        return len(actual) == len(expected) and all(
            _same_data(a, e) for a, e in zip(actual, expected)
        )
    if isinstance(actual, (int, float)) and isinstance(expected, (int, float)):
        return _close(float(actual), float(expected))
    return actual == expected


def _encode(value):
    if isinstance(value, np.ndarray):
        return [_encode(item) for item in value.tolist()]
    if isinstance(value, list):
        return [_encode(item) for item in value]
    if isinstance(value, float):
        return None if math.isnan(value) else float(f"{value:.12g}")
    return value


class ToleranceTests(unittest.TestCase):
    def test_last_bits_of_a_number_are_tolerated(self):
        self.assertTrue(_same_command("SET_CHANNEL_A value=3.54958479e-10", "SET_CHANNEL_A value=3.54958424e-10"))
        self.assertTrue(_same_command("SET_CHANNEL_A value=0.200000000001", "SET_CHANNEL_A value=0.2"))
        self.assertTrue(_same_data([[0.5, None]], [[0.50000000000001, None]]))

    def test_real_differences_are_not(self):
        self.assertFalse(_same_command("SET_CHANNEL_A value=0.2", "SET_CHANNEL_A value=0.21"))
        self.assertFalse(_same_command("SET_CHANNEL_A value=0.2", "SET_CHANNEL_B value=0.2"))
        self.assertFalse(_same_command("SET_CHANNEL_A value=1e-6", "SET_CHANNEL_A value=0"))
        self.assertFalse(_same_data([[0.5, None]], [[0.5, 0.5]]))
        self.assertFalse(_same_data([[0.5]], [[0.5, 0.5]]))


class WriteOrderCases(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])

    def setUp(self):
        self.temp_directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp_directory.cleanup)
        self.services = RuntimeServices()
        self.addCleanup(self.services.shutdown)
        config_path = write_test_json_config(
            Path(self.temp_directory.name) / "device_config.json", DEVICE_ENTRIES
        )
        self.start = create_device_manager_start(self.services, config_path)
        self.window = create_main_window(self.start, self.temp_directory.name, info=ScanInfo)
        self.addCleanup(self._close_window)
        for label in DEVICES:
            simulator = self.simulator(label)
            # Room for every command of a case (the default keeps 500).
            simulator._command_log = collections.deque(maxlen=100_000)
            simulator.connect(f"MOCK::{label}")
            simulator.set_channel("A", 0.0)
            simulator.set_channel("B", 0.0)

    def _close_window(self):
        if not self.window._session_shutdown_complete:
            self.window.shutdown_session()
        self.window.hide()
        self.window.deleteLater()
        self.app.processEvents()

    def simulator(self, label):
        return self.window.equips[label].logic.hardware.simulator

    # --- set-ups used by several cases ---------------------------------

    def configure_artificial(self):
        logic = self.window.artificial_channels_window.current_page.logic
        logic.apply_configuration(
            ORIGINAL_X,
            ORIGINAL_Y,
            "n",
            "E",
            logic.default_coordinate_pairs,
            (-1.0, 1.0),
            (-1.0, 1.0),
            ramp_steps={"wait_ms": 0.0},
        )
        self.window.channels.refresh()

    def activate_shift_compensation(self):
        logic = self.window.channels.compensation
        mapping = logic.add_mapping()
        x = np.arange(0.0, COMP_PERIOD, 2.0)
        logic.set_points(mapping.mapping_id, x, comp_shift(x))
        logic.update_mapping(
            mapping.mapping_id,
            source_set=COMP_SOURCE,
            source_read=COMP_SOURCE,
            target_set=COMP_TARGET,
            target_read=COMP_TARGET,
        )
        logic.fit(mapping.mapping_id, model="cosine", options={"period": COMP_PERIOD})
        self.window.channels.change_compensation(lambda: logic.activate(mapping.mapping_id))

    # --- running and recording -----------------------------------------

    def run_scan(self, levels):
        for label in DEVICES:
            self.simulator(label).reseed(SEED)
        marks = {label: len(self.simulator(label).command_log) for label in DEVICES}
        logic = make_scan_logic(self.window)
        errors = []
        logic.sig_scan_error.connect(errors.append)
        logic.initialize_scan_data({"levels": levels})
        with redirect_stdout(io.StringIO()):
            logic.scan()
        commands = {
            label: [
                _LOG_PREFIX.sub("", entry)
                for entry in self.simulator(label).command_log[marks[label]:]
            ]
            for label in DEVICES
        }
        return {
            "commands": commands,
            "data": [_encode(array) for array in logic.level_data_arrays],
            "errors": list(errors),
        }

    def check(self, name, levels):
        record = self.run_scan(levels)
        path = FIXTURE_DIR / f"{name}.json"
        if RECORD:
            FIXTURE_DIR.mkdir(parents=True, exist_ok=True)
            path.write_text(json.dumps(record, indent=1) + "\n", encoding="utf-8")
        expected = json.loads(path.read_text(encoding="utf-8"))
        self.assertEqual(record["errors"], expected["errors"], "scan errors differ")
        for label in DEVICES:
            actual, wanted = record["commands"][label], expected["commands"][label]
            self.assertEqual(len(actual), len(wanted), f"number of commands of {label} differs")
            for index, (got, want) in enumerate(zip(actual, wanted)):
                if not _same_command(got, want):
                    self.fail(f"command {index} of {label} differs: {got!r} != {want!r}")
        if not _same_data(record["data"], expected["data"]):
            self.assertEqual(
                json.dumps(record["data"]), json.dumps(expected["data"]), "scan data differ"
            )
        return record

    # --- cases -----------------------------------------------------------

    def test_scan_1d(self):
        """One control channel, readouts on two instruments."""
        self.check(
            "scan_1d",
            {
                "level0": level(
                    ["mock_device_1_channel_A"],
                    [-0.5, 0.0, 0.5, 1.0],
                    ["mock_device_1_channel_A", "mock_device_2_channel_B"],
                )
            },
        )

    def test_scan_2d_two_devices_in_one_level(self):
        """Two instruments written in parallel per point, an outer level."""
        self.check(
            "scan_2d",
            {
                "level0": level(
                    ["mock_device_1_channel_A", "mock_device_2_channel_A"],
                    [[0.1, 0.2, 0.3], [-0.1, -0.2, -0.3]],
                    ["mock_device_1_channel_A", "mock_device_2_channel_A", "mock_device_3_channel_B"],
                ),
                "level1": level(
                    ["mock_device_3_channel_B"], [1.0, 2.0], ["mock_device_3_channel_B"]
                ),
            },
        )

    def test_manual_sets_before_and_after(self):
        """Writes before and after a level, including a system channel."""
        self.check(
            "manual_sets",
            {
                "level0": level(
                    ["mock_device_1_channel_A"],
                    [0.1, 0.2],
                    ["mock_device_2_channel_B"],
                    before=[{"mock_device_2_channel_B": 0.25}],
                    after=[{"mock_device_2_channel_B": 0.0}, {"default_wait": 0.0}],
                ),
                "level1": level(
                    ["mock_device_3_channel_B"],
                    [1.0, 2.0],
                    before=[{"mock_device_3_channel_A": 0.5}],
                    after=[{"mock_device_3_channel_A": 0.0}],
                ),
            },
        )

    def test_nan_in_sweep_values_leaves_that_channel(self):
        """A NaN sweep value skips that channel's write and is no refusal."""
        self.check(
            "nan_sweep_values",
            {
                "level0": level(
                    ["mock_device_1_channel_A", "mock_device_1_channel_B"],
                    [[0.1, np.nan, 0.3, np.nan], [0.5, 0.6, np.nan, np.nan]],
                    ["mock_device_1_channel_A", "mock_device_1_channel_B"],
                )
            },
        )

    def test_scan_range_rejection_marks_the_point_nan(self):
        """mock_device_3 channel_A has the scan range [-1, 1]: the refused
        points are NaN at their own level, and their inner level is skipped.
        (Until the phase 2 review fixes the inner level was measured at the
        previous value and saved under the refused one.)"""
        self.check(
            "scan_range_rejection",
            {
                "level0": level(
                    ["mock_device_2_channel_A"], [0.1, 0.2], ["mock_device_2_channel_A"]
                ),
                "level1": level(
                    ["mock_device_3_channel_A"],
                    [-2.0, -0.5, 0.5, 2.0],
                    ["mock_device_3_channel_A", "mock_device_1_channel_B"],
                ),
            },
        )

    def test_refused_write_before_a_level_leaves_its_points_alone(self):
        """A refused write before a level changes no readout: only a refused
        write of the point itself makes it NaN. (Until phase 2 PR 16 the first
        point of the level was NaN: ADR 006 section 8, consequence 1.) The
        scan log names the refused manual set."""
        self.check(
            "refused_manual_set",
            {
                "level0": level(
                    ["mock_device_1_channel_A"],
                    [0.1, 0.2, 0.3],
                    ["mock_device_1_channel_A"],
                    before=[{"mock_device_3_channel_A": 5.0}],
                )
            },
        )

    def test_artificial_pair_in_one_level(self):
        self.configure_artificial()
        self.check(
            "artificial_pair_one_level",
            {
                "level0": level(
                    ["artificial_channel_n", "artificial_channel_E"],
                    [[0.0, 0.5, 1.0, -0.5], [0.0, 0.25, -0.5, 0.5]],
                    [ORIGINAL_X, ORIGINAL_Y, "artificial_channel_n", "artificial_channel_E"],
                )
            },
        )

    def test_artificial_pair_split_over_two_levels(self):
        """n inner, E outer; a few (n, E) points map outside the original
        limits and are NaN; the outer target is completed at the inner level."""
        self.configure_artificial()
        values = [-1.5, -0.5, 0.5, 1.5]
        self.check(
            "artificial_pair_split",
            {
                "level0": level(
                    ["artificial_channel_n"],
                    values,
                    [ORIGINAL_X, ORIGINAL_Y, "artificial_channel_n"],
                ),
                "level1": level(["artificial_channel_E"], values, ["artificial_channel_E"]),
            },
        )

    def test_rejected_outer_artificial_target_completed_at_the_lower_level(self):
        """E = 1.8 is refused with the current n = 0, but the inner n sweep
        brings some (n, 1.8) points back inside the limits."""
        self.configure_artificial()
        self.check(
            "artificial_outer_rejected_completed",
            {
                "level0": level(
                    ["artificial_channel_n"], [1.0, 1.6, 2.0], [ORIGINAL_X, ORIGINAL_Y]
                ),
                "level1": level(["artificial_channel_E"], [0.0, 1.8], ["artificial_channel_E"]),
            },
        )

    def test_refused_last_artificial_point_leaves_the_following_outer_points(self):
        """The last point of the inner n sweep is refused: only that point is
        NaN, and every outer point runs its inner sweep. Re-recorded in phase
        2 PR 14; before, the artificial flag stayed set and every following
        outer point was skipped (ADR 006 section 8, consequence 2)."""
        self.configure_artificial()
        self.check(
            "artificial_refused_last_point",
            {
                "level0": level(
                    ["artificial_channel_n"], [0.0, 0.5, 3.0], [ORIGINAL_X, ORIGINAL_Y]
                ),
                "level1": level(
                    ["mock_device_3_channel_B"], [1.0, 2.0, 3.0], ["mock_device_3_channel_B"]
                ),
            },
        )

    def test_shift_compensation_source_and_target_in_one_level(self):
        """Compensated source and target written in their phases after the
        plain writes of the point; compensated readouts."""
        self.activate_shift_compensation()
        self.check(
            "shift_compensation_one_level",
            {
                "level0": level(
                    [
                        f"compensated_target_{COMP_TARGET}",
                        f"compensated_source_{COMP_SOURCE}",
                        "mock_device_3_channel_B",
                    ],
                    [[0.1, 0.2, 0.3], [0.0, 9.0, 18.0], [1.0, 2.0, 3.0]],
                    [
                        f"compensated_target_{COMP_TARGET}",
                        COMP_SOURCE,
                        COMP_TARGET,
                        "mock_device_3_channel_B",
                    ],
                )
            },
        )

    def test_shift_compensation_source_and_target_in_two_levels(self):
        self.activate_shift_compensation()
        self.check(
            "shift_compensation_two_levels",
            {
                "level0": level(
                    [f"compensated_target_{COMP_TARGET}"],
                    [0.1, 0.2],
                    [f"compensated_target_{COMP_TARGET}", COMP_TARGET],
                ),
                "level1": level(
                    [f"compensated_source_{COMP_SOURCE}"], [0.0, 9.0, 18.0], [COMP_SOURCE]
                ),
            },
        )

    def test_channel_used_in_two_levels(self):
        """The same control channel in both levels; the first active setter of
        a point wins within one level."""
        self.check(
            "channel_in_two_levels",
            {
                "level0": level(
                    ["mock_device_1_channel_A", "mock_device_1_channel_A"],
                    [[0.1, np.nan], [0.7, 0.8]],
                    ["mock_device_1_channel_A"],
                ),
                "level1": level(
                    ["mock_device_1_channel_A"], [0.5, 0.6], ["mock_device_1_channel_A"]
                ),
            },
        )

    def test_averaged_readout(self):
        self.check(
            "averaged_readout",
            {
                "level0": level(
                    ["mock_device_1_channel_A"], [0.1, 0.2, 0.3], ["mock_device_1_channel_A"]
                ),
                "level1": level(
                    ["mock_device_2_channel_A"],
                    [1.0, 2.0],
                    ["level0_average_mock_device_1_channel_A", "mock_device_2_channel_A"],
                ),
            },
        )

    def test_array_readout_block(self):
        """A spectrum read once per outer point fills the fixed level."""
        user = level(
            ["mock_device_1_channel_A"],
            [0.0, 0.5],
            ["mock_device_1_spectrum", "mock_device_1_channel_A"],
        )
        user["setters"]["setter0"].update(
            {"explicit": True, "explicit_setting": [0.0, 0.5], "destinations": [0.0, 0.5]}
        )
        user["setting_method"] = ""
        levels = sync_fixed_levels({"level0": user}, self.window.array_catalog).levels
        self.check("array_block", levels)

    def _device_error_case(self, name, fail_after):
        self.simulator("mock_device_2").activate_fail_after(fail_after)
        self.check(
            name,
            {
                "level0": level(
                    ["mock_device_1_channel_A", "mock_device_2_channel_A"],
                    [[0.1, 0.2, 0.3, 0.4], [0.1, 0.2, 0.3, 0.4]],
                    ["mock_device_1_channel_A", "mock_device_2_channel_A"],
                )
            },
        )

    def test_device_error_in_a_parallel_write_stops_the_scan(self):
        """An instrument error inside a parallel write is the scan error, with
        its context, after the other instrument of that point has finished."""
        self._device_error_case("device_write_error", 3)

    def test_device_error_in_a_parallel_read_stops_the_scan(self):
        self._device_error_case("device_read_error", 4)


if __name__ == "__main__":
    unittest.main()
