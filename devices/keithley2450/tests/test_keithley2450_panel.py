"""keithley2450 through the default registry, the shared VISA runtime, the
bridge and the old core (offscreen Qt). Fake instrument only; no hardware."""

from __future__ import annotations

import os
import tempfile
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
from devices.keithley2450.tests.fake_2450 import Fake2450, fake_visa
from zui.bridge.widget import BridgeWidget

ADDRESS = "GPIB0::18::INSTR"
REPOSITORY_ROOT = Path(__file__).resolve().parents[3]


def _profile(directory):
    root = Path(directory)
    return ProfileConfig(
        schema_version=1,
        profile="keithley2450",
        paths=ProfilePaths(save=root / "data", backup=None),
        devices=(
            DeviceConfig(
                id="keithley2450_tg",
                driver="keithley2450",
                enabled=True,
                connect_on_start=False,
                connection={"address": ADDRESS},
                scan_channels=ChannelFilters(setters=None, getters=None),
            ),
        ),
        source_path=root / "k.xlsx",
        repository_root=REPOSITORY_ROOT,
    )


class Keithley2450PanelTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])

    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.instrument = Fake2450()
        services = self.services = RuntimeServices(visa=fake_visa({ADDRESS: self.instrument}))
        self.addCleanup(services.shutdown)
        self.manager = DeviceManager(build_default_registry(), services)
        self.manager.load_profile(_profile(directory.name))
        self.window = MainWindow(
            info=ScanInfo, save_path=directory.name, backup_main_path=None,
            device_manager=self.manager,
        )
        self.addCleanup(self._close_window)
        self.widget = self.window.equips["keithley2450_tg"]
        self.widget.runner.device.settings_path = Path(directory.name) / "keithley2450.json"

    def _close_window(self):
        if not self.window._session_shutdown_complete:
            self.window.shutdown_session()
        self.window.hide()
        self.window.deleteLater()
        self.app.processEvents()

    def test_panel_and_scan_channels(self):
        self.assertIsInstance(self.widget, BridgeWidget)
        boxes = [b for b in self.widget.findChildren(QtWidgets.QGroupBox) if b.title() != "Device log"]
        boxes.sort(key=lambda box: box.mapTo(self.widget, box.rect().topLeft()).y())
        self.assertEqual([b.title() for b in boxes], ["Connection", "Source", "Measurement", "Settings"])
        self.assertEqual(
            set(self.window.setter_equipment_info["keithley2450_tg"]),
            {"source_voltage", "source_current"},
        )
        self.assertLessEqual(
            {"voltage", "current", "source_voltage", "source_current"},
            set(self.window.getter_equipment_info["keithley2450_tg"]),
        )

    def test_scan_write_and_read_then_shutdown_leaves_the_output_on(self):
        self.instrument.output = True
        self.assertTrue(self.widget.connect_device(ADDRESS, 5.0))
        self.assertIs(self.widget.runner.device.driver.visa, self.services.visa)
        logic = self.widget.logic
        self.instrument.clear_log()
        self.assertIsNone(logic.set_source_voltage(0.02))
        self.assertAlmostEqual(logic.get_voltage(), 0.02)
        self.assertAlmostEqual(logic.get_current(), 2e-8)
        self.assertIn(":SOUR:VOLT 0.02", self.instrument.commands())
        self.instrument.clear_log()
        self.window.shutdown_session()
        self.assertTrue(self.manager.teardown_report.succeeded)
        self.assertEqual([c for c in self.instrument.commands() if "?" not in c], [])
        self.assertTrue(self.instrument.output)
        self.assertEqual(self.instrument.levels["VOLT"], 0.02)


if __name__ == "__main__":
    unittest.main()
