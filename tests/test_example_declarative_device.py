"""The 30-line example device (``tests/fixtures/example_declarative_device.py``)
works end to end (v2 phase 1, PR 9): registered with
``declarative_registration`` in a temporary registry, built by the real
``DeviceManager`` into a real ``MainWindow``, scanned by the existing scan
engine, and shown in its ``AutoPanel``. Fake driver; no hardware. Offscreen Qt.
"""

from __future__ import annotations

import os
import tempfile
import time
import unittest
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import numpy as np
from PyQt6 import QtWidgets

from core.device_management import (
    ChannelFilters,
    DeviceConfig,
    DeviceManager,
    DriverRegistry,
    ProfileConfig,
    ProfilePaths,
)
from core.mainWindow import MainWindow
from core.scan_info import ScanInfo
from core.scan_logic import ScanLogic
from core.shared_runtime import RuntimeServices
from tests.fixtures.example_declarative_device import ExampleDevice
from zui.auto_panel import AutoPanel
from zui.bridge.registration import declarative_registration

LABEL = "example_0"
WAIT_S = 5.0


def _profile(directory):
    root = Path(directory)
    config = DeviceConfig(
        id=LABEL,
        driver="example_device",
        enabled=True,
        connect_on_start=False,
        connection={"address": "EXAMPLE::1"},
        scan_channels=ChannelFilters(setters=None, getters=None),
    )
    return ProfileConfig(
        schema_version=1,
        profile="example",
        paths=ProfilePaths(save=root / "data", backup=None),
        devices=(config,),
        source_path=root / "example.xlsx",
        repository_root=Path(__file__).resolve().parents[1],
    )


class ExampleDeviceTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])

    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        services = RuntimeServices()
        self.addCleanup(services.shutdown)
        registration = declarative_registration(
            "example_device", "tests.fixtures.example_declarative_device", "ExampleDevice"
        )
        manager = DeviceManager(DriverRegistry((registration,)), services)
        manager.load_profile(_profile(directory.name))
        self.window = MainWindow(
            info=ScanInfo,
            save_path=directory.name,
            backup_main_path=None,
            device_manager=manager,
        )
        self.addCleanup(self._close_window)
        self.panel = self.window.equips[LABEL]

    def _close_window(self):
        if not self.window._session_shutdown_complete:
            self.window.shutdown_session()
        self.window.hide()
        self.window.deleteLater()
        self.app.processEvents()

    def test_declaration_is_complete(self):
        spec = ExampleDevice.spec()
        self.assertEqual(spec.readouts, ("voltage", "current"))
        self.assertEqual(spec.controls, ("voltage",))
        self.assertIn("averages", spec.parameters)
        self.assertIn("zero", spec.actions)

    def test_scan_channels_are_the_scan_parameters(self):
        self.assertEqual(self.window.setter_equipment_info[LABEL], ["voltage"])
        self.assertEqual(self.window.getter_equipment_info[LABEL], ["current", "voltage"])

    def test_one_dimensional_scan_through_the_scan_engine(self):
        self.assertTrue(self.panel.connect_device("EXAMPLE::1", 2.0))
        values = [-2.0, 0.0, 1.0, 4.0]
        levels = {
            "level0": {
                "setters": {"setter0": {"channel": f"{LABEL}_voltage"}},
                "getters": [f"{LABEL}_voltage", f"{LABEL}_current"],
                "setting_array": np.array([values]),
                "settle_time": 0.0,
                "start_wait_time": 0.0,
                "manual_set_before": [],
                "manual_set_after": [],
            }
        }
        logic = ScanLogic(channels=self.window.channel_service)
        errors = []
        logic.sig_scan_error.connect(errors.append)
        logic.initialize_scan_data({"levels": levels})
        self.window.stop_equipments_for_scanning([LABEL])
        try:
            logic.scan()
        finally:
            self.window.start_equipments([LABEL])
        self.assertEqual(errors, [])
        voltage, current = logic.level_data_arrays[0]
        np.testing.assert_array_equal(voltage, values)
        np.testing.assert_allclose(current, np.array(values) / 1000.0)
        self.assertEqual(logic.completed_points, len(values))

    def test_auto_panel_shows_the_parameters_and_the_action(self):
        self.assertIsInstance(self.panel, AutoPanel)
        find = self.panel.findChild
        self.assertIsNotNone(find(QtWidgets.QDoubleSpinBox, "voltage_editor"))
        self.assertIsNotNone(find(QtWidgets.QLabel, "current_value"))
        self.assertIsNone(find(QtWidgets.QPushButton, "current_set"))  # readout only
        self.assertIsNotNone(find(QtWidgets.QSpinBox, "averages_editor"))
        button = find(QtWidgets.QPushButton, "zero_button")
        self.assertEqual(button.text(), "Zero output")

    def test_action_button_runs_the_action(self):
        self.assertTrue(self.panel.connect_device("EXAMPLE::1", 2.0))
        self.panel.logic.set_voltage(3.0)
        self.panel.findChild(QtWidgets.QPushButton, "zero_button").click()
        driver = self.panel.runner.device.driver
        deadline = time.monotonic() + WAIT_S
        while driver.voltage != 0.0 and time.monotonic() < deadline:
            self.app.processEvents()
            time.sleep(0.002)
        self.assertEqual(driver.voltage, 0.0)


if __name__ == "__main__":
    unittest.main()
