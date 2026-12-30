"""Shift Compensation wired into a real MainWindow with two simulated devices:
mock_device, and sim_device in ``SimDeviceShiftCompensationMainWindowTests``."""

from __future__ import annotations

import copy
import os
import tempfile
import types
import unittest
from pathlib import Path
from unittest import mock

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import numpy as np
from PyQt6 import QtWidgets

from zcore.channels.in_use import RunningWork
from zcore.channels.catalog import DeviceCatalogBusyError
from core.device_management import DeviceSnapshot
from core.scan import Scan
from core.shared_runtime import RuntimeServices
from tests.device_config_fixture import (
    MOCK_DEVICE_ENTRIES,
    SIM_DEVICE_ENTRIES,
    create_device_manager_start,
    create_main_window,
    write_test_json_config,
)

# A short period keeps the written source values inside sim_device's
# declared channel limits (-10 to 10 V).
PERIOD = 36.0


def shift(x):
    return 0.1 * np.cos(2 * np.pi * np.asarray(x, dtype=float) / PERIOD)


class ShiftCompensationMainWindowTests(unittest.TestCase):
    DEVICE_ROWS = MOCK_DEVICE_ENTRIES

    @classmethod
    def setUpClass(cls):
        cls.app = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])

    def setUp(self):
        self.temp_directory = tempfile.TemporaryDirectory()
        self.services = RuntimeServices()
        config_path = write_test_json_config(
            Path(self.temp_directory.name) / "device_config.json", self.DEVICE_ROWS
        )
        self.start = create_device_manager_start(self.services, config_path)
        self.manager = self.start.manager
        self.window = create_main_window(self.start, self.temp_directory.name)
        self.logic = self.window.channels.compensation
        self.labels = tuple(row["name"] for row in self.DEVICE_ROWS)
        self.source = f"{self.labels[0]}_channel_A"
        self.target = f"{self.labels[1]}_channel_B"
        for label in self.labels:
            self.connect_device(label)

    def connect_device(self, label):
        hardware = self.window.equips[label].logic.hardware
        if not hardware.connected:
            hardware.connect(f"MOCK::{label}")

    def tearDown(self):
        if not self.window._session_shutdown_complete:
            self.window.shutdown_session()
        self.window.hide()
        self.window.deleteLater()
        self.app.processEvents()
        self.services.shutdown()
        self.temp_directory.cleanup()

    def _fitted_mapping(self):
        mapping = self.logic.add_mapping()
        x = np.arange(0.0, PERIOD, 2.0)
        self.logic.set_points(mapping.mapping_id, x, shift(x))
        self.logic.update_mapping(
            mapping.mapping_id,
            source_set=self.source,
            source_read=self.source,
            target_set=self.target,
            target_read=self.target,
        )
        self.logic.fit(mapping.mapping_id, model="cosine", options={"period": PERIOD})
        return mapping

    def _activate(self, mapping):
        return self.window.channels.change_compensation(
            lambda: self.logic.activate(mapping.mapping_id)
        )

    def test_activation_publishes_and_deactivation_removes_channels(self):
        self.assertNotIn("compensated_source", self.window.setter_equipment_info)
        mapping = self._fitted_mapping()
        self._activate(mapping)
        self.assertEqual(self.window.setter_equipment_info["compensated_source"], [self.source])
        self.assertEqual(self.window.setter_equipment_info["compensated_target"], [self.target])
        self.assertEqual(self.window.getter_equipment_info["compensated_target"], [self.target])
        self.assertIn("compensated_target", self.window.channels.router_catalog())

        self.window.channels.service.write(self.source, 0.0)
        self.window.channels.service.write(self.target, 0.5)
        self.assertTrue(self.window.channels.service.write(f"compensated_source_{self.source}", 9.0).written)
        # The simulated devices add a little readback noise.
        self.assertAlmostEqual(self.window.channels.service.read(self.source), 9.0, delta=0.01)
        self.assertAlmostEqual(
            self.window.channels.service.read(f"compensated_target_{self.target}"),
            0.5 + float(shift(9.0) - shift(0.0)),
            delta=0.01,
        )

        self.window.channels.change_compensation(
            lambda: self.logic.deactivate(mapping.mapping_id)
        )
        self.assertNotIn("compensated_source", self.window.setter_equipment_info)
        self.assertNotIn("compensated_target", self.window.channels.router_catalog())

    def test_refused_change_restores_the_mapping_state(self):
        mapping = self._fitted_mapping()
        with mock.patch.object(
            self.window.channels.host, "blockers", return_value=("queue thread",)
        ):
            with self.assertRaises(DeviceCatalogBusyError):
                self._activate(mapping)
        self.assertFalse(self.logic.get(mapping.mapping_id).active)
        self.assertNotIn("compensated_source", self.window.setter_equipment_info)

    def test_removed_device_deactivates_instead_of_blocking(self):
        # Removes a device at run time: mock-only (see the sim_device class).
        mapping = self._fitted_mapping()
        self._activate(mapping)
        self.assertEqual(self.window.channels.consumer.references({self.target}, set(), set()), ())
        base = self.manager.snapshot()
        kept = self.labels[:1]
        snapshot = DeviceSnapshot(
            records=(),
            equipment={label: base.equipment[label] for label in kept},
            setter_filters={label: base.setter_filters.get(label) for label in kept},
            getter_filters={label: base.getter_filters.get(label) for label in kept},
        )
        self.window.channels.replace_devices(snapshot)
        current = self.logic.get(mapping.mapping_id)
        self.assertFalse(current.active)
        self.assertIn("not available", current.note)
        self.assertNotIn("compensated_target", self.window.setter_equipment_info)

    def test_a_running_scan_locks_only_the_mapping_it_uses(self):
        used, other = self._fitted_mapping(), self._fitted_mapping()
        self._activate(used)
        channels = self.window.channels
        work = RunningWork("the running scan 'map'", written=frozenset({f"compensated_target_{self.target}"}))
        with mock.patch.object(channels.consumer, "running", return_value=(work,)):
            self.assertEqual(channels.compensation_users(), {used.mapping_id: "the running scan 'map'"})
            for change in (
                lambda: self.logic.deactivate(used.mapping_id),
                lambda: self.logic.fit(used.mapping_id, model="polynomial", options={"order": 2}),
                lambda: self.logic.load_mappings([]),
            ):
                before = copy.deepcopy(self.logic.get(used.mapping_id))
                with self.assertRaisesRegex(DeviceCatalogBusyError, "The running scan 'map' uses the mapping"):
                    channels.change_compensation(change)
                self.assertEqual(self.logic.get(used.mapping_id), before)
            # Another name, and the other mapping, are free.
            channels.change_compensation(lambda: self.logic.update_mapping(used.mapping_id, name="top"))
            channels.change_compensation(lambda: self.logic.remove_mapping(other.mapping_id))
        channels.change_compensation(lambda: self.logic.deactivate(used.mapping_id))
        self.assertNotIn("compensated_target", self.window.setter_equipment_info)

    def test_write_and_read_are_recorded(self):
        record = self.window.channels.record
        self.assertTrue(self.window.channels.service.write(self.source, 1.25).written)
        self.assertEqual(record.latest_write(self.source).value, 1.25)
        value = self.window.channels.service.read(self.target)
        self.assertEqual(record.latest_reading(self.target).value, float(value))
        self.assertFalse(self.window.channels.service.write(self.source, float("nan")).written)

    def test_scan_range_denial_returns_false_and_is_not_recorded(self):
        self.window.channels.set_scan_range_limits({(self.labels[0], "channel_A"): (0.0, 1.0)})
        self.assertFalse(self.window.channels.service.write(self.source, 5.0).written)
        self.assertIsNone(self.window.channels.record.latest_write(self.source))

    def test_window_lists_raw_channels_only(self):
        mapping = self._fitted_mapping()
        self._activate(mapping)
        self.window.open_shift_compensation_window()
        window = self.window.shift_compensation_window
        self.assertIsNotNone(window)
        labels = {next(iter(choice)) for choice in window._setter_choices}
        self.assertIn(self.labels[0], labels)
        self.assertNotIn("compensated_source", labels)
        self.assertNotIn("default", labels)
        block = window.block(mapping.mapping_id)
        self.assertTrue(block.active_check.isChecked())
        self.assertFalse(block.source_set_menu.isEnabled())
        self.assertTrue(block.fit_button.isEnabled())
        window.close()

    def test_scan_record_and_participating_devices(self):
        mapping = self._fitted_mapping()
        self._activate(mapping)
        fake_scan = types.SimpleNamespace(
            main_window=self.window,
            info={"name": "qwp_map"},
        )
        lines = Scan._begin_shift_compensation_record(fake_scan)
        self.assertEqual(len(lines), 1)
        record = fake_scan._shift_compensation_record
        self.assertEqual(record["scan"]["name"], "qwp_map")
        self.assertEqual(len(record["active"]), 1)

        reference = types.SimpleNamespace(
            kind="setter", channel=f"compensated_target_{self.target}", access="set"
        )
        fake_scan.channel_references = lambda: [reference]
        self.assertEqual(
            Scan._resolve_participating_device_ids(fake_scan),
            self.labels,
        )

        payload = Scan._add_shift_compensation_record(fake_scan, {"name": "qwp_map"})
        self.assertEqual(payload["shift_compensation"]["scan"]["name"], "qwp_map")
        self.assertIsNot(payload["shift_compensation"], record)
        self.assertNotIn("shift_compensation", fake_scan.info)

    def test_record_without_active_mappings_is_empty(self):
        fake_scan = types.SimpleNamespace(main_window=self.window, info={})
        self.assertEqual(Scan._begin_shift_compensation_record(fake_scan), [])
        payload = Scan._add_shift_compensation_record(fake_scan, {})
        self.assertEqual(payload["shift_compensation"]["active"], [])
        self.assertIn("recorded_at", payload["shift_compensation"])


class SimDeviceShiftCompensationMainWindowTests(ShiftCompensationMainWindowTests):
    """The same tests on two sim_device instances (phase 1 parity)."""

    DEVICE_ROWS = SIM_DEVICE_ENTRIES

    def connect_device(self, label):
        self.assertTrue(self.window.equips[label].connect_device("SIM::INSTR", 2.0))

    @unittest.skip("runtime device removal is mock-only; declarative registrations refuse it")
    def test_removed_device_deactivates_instead_of_blocking(self):
        pass


if __name__ == "__main__":
    unittest.main()
