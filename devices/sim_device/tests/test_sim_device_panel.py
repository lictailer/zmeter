"""sim_device through the default registry, the bridge and the old core
(offscreen Qt). Simulated instrument only; no hardware.

The panel is the generated ``AutoPanel`` (``BridgeWidget``); the scan sees
the bridge facade. Detailed parity with ``mockDevice`` (same scan data for
the same seed) is in ``tests/test_sim_device_parity.py`` (phase 1, PR 9).
"""

from __future__ import annotations

import os
import tempfile
import time
import unittest
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PyQt6 import QtWidgets

from core.device_management import (
    ChannelFilters,
    DeviceConfig,
    DeviceManager,
    ProfileConfig,
    ProfilePaths,
    build_default_registry,
)
from core.mainWindow import MainWindow
from core.scan_info import ScanInfo
from core.shared_runtime import RuntimeServices
from zui.bridge.widget import BridgeWidget

WAIT_S = 5.0
REPOSITORY_ROOT = Path(__file__).resolve().parents[3]

# Channels sim_device adds to the mock's: setpoint readouts of the ramped
# controls, the amplifier gain (a snapshot value, so also a readout), the
# amplifier outputs and the cryostat temperature.
EXTRA_READOUTS = {"ramp_channel_A", "ramp_channel_B", "gain", "X", "Y", "temperature"}


def _config(device_id, driver):
    return DeviceConfig(
        id=device_id,
        driver=driver,
        enabled=True,
        connect_on_start=False,
        connection={"address": "SIM::PANEL"},
        scan_channels=ChannelFilters(setters=None, getters=None),
    )


def _profile(directory):
    root = Path(directory)
    return ProfileConfig(
        schema_version=1,
        profile="sim",
        paths=ProfilePaths(save=root / "data", backup=None),
        devices=(_config("mock_device_0", "mock_device"), _config("sim_device_0", "sim_device")),
        source_path=root / "sim.xlsx",
        repository_root=REPOSITORY_ROOT,
    )


class SimDevicePanelTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])

    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        services = RuntimeServices()
        self.addCleanup(services.shutdown)
        self.manager = DeviceManager(build_default_registry(), services)
        self.manager.load_profile(_profile(directory.name))
        self.window = MainWindow(
            info=ScanInfo,
            save_path=directory.name,
            backup_main_path=None,
            device_manager=self.manager,
        )
        self.addCleanup(self._close_window)
        self.widget = self.window.equips["sim_device_0"]

    def _close_window(self):
        if not self.window._session_shutdown_complete:
            self.window.shutdown_session()
        self.window.hide()
        self.window.deleteLater()
        self.app.processEvents()

    def wait_until(self, predicate, message):
        until = time.monotonic() + WAIT_S
        while time.monotonic() < until:
            self.app.processEvents()
            if predicate():
                return
            time.sleep(0.002)
        self.assertTrue(predicate(), message)

    def test_default_registry_builds_a_bridge_panel(self):
        self.assertIsInstance(self.widget, BridgeWidget)
        # The Runner is named after the device id (phase 2 PR 5), not the driver.
        self.assertEqual(self.widget.runner.name, "sim_device_0")
        titles = {box.title() for box in self.widget.findChildren(QtWidgets.QGroupBox)}
        self.assertLessEqual({"Channels", "Faults", "Amplifier", "Cryostat"}, titles)

    def test_scan_channels_are_the_mock_channels_plus_extras(self):
        setters = self.window.setter_equipment_info
        getters = self.window.getter_equipment_info
        self.assertEqual(set(setters["sim_device_0"]), set(setters["mock_device_0"]))
        self.assertEqual(
            set(getters["sim_device_0"]), set(getters["mock_device_0"]) | EXTRA_READOUTS
        )

    def test_connect_read_write_and_terminate(self):
        self.assertTrue(self.widget.connect_device("SIM::PANEL", 2.0))
        logic = self.widget.logic
        self.assertIsNone(logic.set_channel_B(-2.0))
        self.assertAlmostEqual(logic.get_channel_B(), -2.0, delta=0.01)
        self.assertEqual(logic.array_shape_frame(), (8, 12))
        self.assertEqual(len(logic.get_spectrum()), 64)
        self.assertTrue(self.widget.runner.set("output_enabled", True, source="panel").ok)
        driver = self.widget.runner.device.driver
        self.window.shutdown_session()
        self.assertTrue(self.manager.teardown_report.succeeded)
        self.assertTrue(driver.get_output_enabled())  # program close writes no safe value
        # The set value is untouched (read from the simulator: the driver is disconnected).
        self.assertEqual(driver.simulator._channel_values["B"], -2.0)
        self.assertFalse(driver.connected)

    def test_panel_shows_connected_state(self):
        self.widget.request_connect("SIM::PANEL")
        self.wait_until(lambda: self.widget.runner.is_connected, "connect did not finish")
        self.wait_until(
            lambda: "Connected to 'SIM::PANEL'" in self.widget.log_view.toPlainText(),
            "connect was not logged in the panel",
        )


if __name__ == "__main__":
    unittest.main()
