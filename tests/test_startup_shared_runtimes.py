from __future__ import annotations

import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PyQt6 import QtWidgets

import start_zmeter
from core.shared_runtime import RuntimeServices
from start_zmeter import (
    REPOSITORY_ROOT,
    create_profile_session,
)
from tests.device_config_fixture import create_device_manager_start, write_test_json_config
from tests.excel_config_fixture import write_test_device_config


class StartupSharedRuntimeTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])

    def test_temporary_mock_workbook_constructs_no_vendor_runtime(self):
        # The workbook start (--profile <file>.xlsx), kept until phase 2 call 5.
        config_directory = tempfile.TemporaryDirectory()
        self.addCleanup(config_directory.cleanup)
        config_path = write_test_device_config(
            Path(config_directory.name) / "mock.xlsx"
        )
        services = RuntimeServices()
        self.addCleanup(services.shutdown)
        profile, manager = create_profile_session(services, config_path)
        self.addCleanup(manager.teardown_all)
        snapshot = manager.snapshot()

        self.assertEqual(profile.profile, "mock")
        self.assertEqual(profile.source_path, config_path.resolve())
        self.assertEqual(profile.paths.save, REPOSITORY_ROOT / "data")
        self.assertIsNone(profile.paths.backup)
        self.assertEqual(
            tuple(snapshot.equipment),
            ("mock_device_1", "mock_device_2"),
        )
        self.assertEqual(
            dict(snapshot.setter_filters),
            {"mock_device_1": None, "mock_device_2": None},
        )
        self.assertEqual(
            dict(snapshot.getter_filters),
            {"mock_device_1": None, "mock_device_2": None},
        )
        self.assertTrue(
            all(
                not record.instance.logic.hardware.connected
                for record in snapshot.records
            )
        )
        self.assertFalse(services.visa.diagnostics["manager_created"])
        self.assertFalse(services.kinesis.diagnostics["validated"])

    def test_mock_json_config_constructs_no_vendor_runtime(self):
        """The default start (Device Manager, phase 2 PR 8) builds mock
        devices from a JSON device config without any vendor runtime."""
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

    def test_qt_options_are_consumed_before_strict_workbook_parsing(self):
        script = r"""
from pathlib import Path
from PyQt6 import QtWidgets
from start_zmeter import _parse_launch_options

app = QtWidgets.QApplication([
    "zmeter", "-platform", "offscreen",
    "--profile", "session.xlsx",
])
options = _parse_launch_options(app.arguments()[1:])
assert options.profile == Path("session.xlsx")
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

    def test_relative_workbook_path_is_resolved_from_repository_not_current_directory(self):
        services = RuntimeServices()
        self.addCleanup(services.shutdown)
        original_directory = Path.cwd()

        with (
            tempfile.TemporaryDirectory() as repository,
            tempfile.TemporaryDirectory() as directory,
        ):
            repository_root = Path(repository)
            workbook_path = write_test_device_config(
                repository_root / "mock.xlsx"
            )
            try:
                os.chdir(directory)
                with mock.patch.object(
                    start_zmeter,
                    "REPOSITORY_ROOT",
                    repository_root,
                ):
                    profile, manager = create_profile_session(
                        services,
                        Path("mock.xlsx"),
                    )
            finally:
                os.chdir(original_directory)

            manager.teardown_all()
            self.assertEqual(profile.source_path, workbook_path.resolve())
            self.assertEqual(profile.paths.save, (repository_root / "data").resolve())

    def test_disabled_workbook_entry_never_calls_its_registered_factory(self):
        services = RuntimeServices()
        self.addCleanup(services.shutdown)

        with tempfile.TemporaryDirectory() as directory:
            profile_path = write_test_device_config(
                Path(directory) / "disabled.xlsx",
                rows=(
                    {
                        "id": "disabled_mock",
                        "driver": "mock_device",
                        "enabled": False,
                        "connect_on_start": False,
                        "address": "MOCK::INSTR",
                    },
                ),
            )
            with mock.patch(
                "core.device_management.registrations.import_module",
                side_effect=AssertionError("disabled factory must stay lazy"),
            ) as factory:
                profile, manager = create_profile_session(services, profile_path)

        self.addCleanup(manager.teardown_all)
        self.assertFalse(profile.devices[0].enabled)
        self.assertEqual(manager.snapshot().records, ())
        factory.assert_not_called()
        self.assertFalse(services.visa.diagnostics["manager_created"])
        self.assertFalse(services.kinesis.diagnostics["validated"])


if __name__ == "__main__":
    unittest.main()
