from __future__ import annotations

import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PyQt6 import QtWidgets

from core.shared_runtime import RuntimeServices
from start_zmeter import REPOSITORY_ROOT
from tests.device_config_fixture import create_device_manager_start, write_test_json_config


class StartupSharedRuntimeTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])

    def test_mock_json_config_constructs_no_vendor_runtime(self):
        """The start builds mock devices from a JSON device config without any
        vendor runtime."""
        config_directory = tempfile.TemporaryDirectory()
        self.addCleanup(config_directory.cleanup)
        config_path = write_test_json_config(
            Path(config_directory.name) / "device_config.json"
        )
        services = RuntimeServices()
        self.addCleanup(services.shutdown)
        start = create_device_manager_start(services, config_path)
        self.addCleanup(start.manager.teardown_all)
        snapshot = start.manager.snapshot()

        self.assertEqual(start.session.names, ("mock_device_1", "mock_device_2"))
        self.assertEqual(tuple(snapshot.equipment), ("mock_device_1", "mock_device_2"))
        self.assertEqual(
            dict(snapshot.setter_filters),
            {"mock_device_1": None, "mock_device_2": None},
        )
        self.assertTrue(
            all(not record.instance.logic.hardware.connected for record in snapshot.records)
        )
        self.assertFalse(services.visa.diagnostics["manager_created"])
        self.assertFalse(services.kinesis.diagnostics["validated"])

    def test_launcher_import_does_not_import_any_device_or_vendor_module(self):
        script = r"""
import sys
import start_zmeter

watched = (
    "mockDevice", "devices", "pyvisa", "clr", "nidaqmx", "PyDAQmx",
    "BBD30X", "opticool", "sr830", "sr860", "tlpm",
)
loaded = sorted(
    name for name in sys.modules
    if any(name == prefix or name.startswith(prefix + ".") for prefix in watched)
)
if loaded:
    raise SystemExit("unexpected launcher import: " + ", ".join(loaded))
print("launcher import remained device/vendor free")
"""
        result = subprocess.run(
            [sys.executable, "-B", "-c", script],
            cwd=REPOSITORY_ROOT,
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )

        self.assertEqual(result.returncode, 0, result.stderr or result.stdout)
        self.assertIn("device/vendor free", result.stdout)

    def test_qt_options_are_consumed_before_the_strict_launch_options(self):
        script = r"""
from pathlib import Path
from PyQt6 import QtWidgets
from start_zmeter import _parse_launch_options

app = QtWidgets.QApplication([
    "zmeter", "-platform", "offscreen",
    "--profile", "session.json",
])
options = _parse_launch_options(app.arguments()[1:])
assert options.profile == Path("session.json")
print("Qt options and strict launcher options separated")
"""
        result = subprocess.run(
            [sys.executable, "-B", "-c", script],
            cwd=REPOSITORY_ROOT,
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )

        self.assertEqual(result.returncode, 0, result.stderr or result.stdout)
        self.assertIn("strict launcher options separated", result.stdout)


if __name__ == "__main__":
    unittest.main()
