"""mockDevice and sim_device side by side: the phase 1 acceptance (v2 phase 1,
PR 9).

Both devices are built by the default registry into one real ``MainWindow``
and measured through the real scan engine (``ScanLogic`` with
the main window's channel service and array catalog). Each has its
own ``MockDeviceSimulator``. Simulated instruments only; no hardware.
Offscreen Qt.

After connect the Runner reads every readable parameter once, which draws
random numbers the legacy mock does not draw, so every comparison reseeds
both simulators first. Command logs are not compared: Runner ramps issue a
different number of simulator commands than the simulator's own ramp.

The per-point overhead of the Runner round trip is measured, not asserted,
by ``ScanOverheadMeasurement`` (``ZMETER_MEASURE_OVERHEAD=1``).
"""

from __future__ import annotations

import os
import statistics
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import numpy as np
from PyQt6 import QtWidgets

from core.device_management.channel_host import DeviceChannelHost
from core.array_getters import describe_array_getter
from core.array_levels import sync_fixed_levels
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
from core.scan_logic import ScanLogic
from core.setup_capture.runtime import SKIP_NO_GETTERS, SnapshotRun
from core.shared_runtime import RuntimeServices
from devices.sim_device.driver import ROOM_TEMPERATURE_K
from zcore.channels import WriteSource
from zcore.runner import Operation, Source

SEED = 12345
MOCK = "mock_device_0"
SIM = "sim_device_0"
# The scan channels sim_device adds to the mock's (PR 8).
EXTRA_READOUTS = {"ramp_channel_A", "ramp_channel_B", "gain", "X", "Y", "temperature"}
REPOSITORY_ROOT = Path(__file__).resolve().parents[1]
CONNECT_TIMEOUT_S = 2.0


def _config(device_id, driver):
    return DeviceConfig(
        id=device_id,
        driver=driver,
        enabled=True,
        connect_on_start=False,
        connection={"address": "SIM::PARITY"},
        scan_channels=ChannelFilters(setters=None, getters=None),
    )


def _profile(directory):
    root = Path(directory)
    return ProfileConfig(
        schema_version=1,
        profile="parity",
        paths=ProfilePaths(save=root / "data", backup=None),
        devices=(_config(MOCK, "mock_device"), _config(SIM, "sim_device")),
        source_path=root / "parity.xlsx",
        repository_root=REPOSITORY_ROOT,
    )


def one_dimensional_scan(setter, values, getters):
    """Scan levels: ``setter`` swept over ``values``, ``getters`` read at each
    point."""
    return {
        "level0": {
            "setters": {"setter0": {"channel": setter}},
            "getters": list(getters),
            "setting_array": np.array([list(values)], dtype=float),
            "settle_time": 0.0,
            "start_wait_time": 0.0,
            "manual_set_before": [],
            "manual_set_after": [],
        }
    }


class TwoDeviceWindowCase(unittest.TestCase):
    """A real ``MainWindow`` with a connected mock_device and sim_device."""

    @classmethod
    def setUpClass(cls):
        cls.app = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])

    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.directory = Path(directory.name)
        services = RuntimeServices()
        self.addCleanup(services.shutdown)
        manager = DeviceManager(build_default_registry(), services)
        manager.load_profile(_profile(directory.name))
        self.window = MainWindow(
            info=ScanInfo,
            save_path=directory.name,
            backup_main_path=None,
            device_manager=manager,
        )
        self.addCleanup(self._close_window)
        self.window.equips[MOCK].logic.connect_device("SIM::PARITY")
        self.assertTrue(self.window.equips[SIM].connect_device("SIM::PARITY", CONNECT_TIMEOUT_S))

    def _close_window(self):
        if not self.window._session_shutdown_complete:
            self.window.shutdown_session()
        self.window.hide()
        self.window.deleteLater()
        self.app.processEvents()

    def logic(self, label):
        return self.window.equips[label].logic

    def simulator(self, label):
        if label == MOCK:
            return self.logic(MOCK).hardware.simulator
        return self.window.equips[SIM].runner.device.driver.simulator

    def run_scan(self, label, getters, values):
        """Run a 1D scan of ``<label>_channel_A`` through the scan engine,
        reading ``<label>_<getter>``, with the simulator freshly seeded.
        Returns the finished ``ScanLogic``."""
        levels = one_dimensional_scan(
            f"{label}_channel_A", values, [f"{label}_{name}" for name in getters]
        )
        levels = sync_fixed_levels(levels, self.window.array_catalog).levels
        logic = ScanLogic(channels=self.window.channel_service)
        errors = []
        logic.sig_scan_error.connect(errors.append)
        logic.initialize_scan_data({"levels": levels})
        self.window.stop_equipments_for_scanning([label])
        try:
            self.simulator(label).reseed(SEED)
            logic.scan()
        finally:
            self.window.start_equipments([label])
        self.assertEqual(errors, [], label)
        return logic


class ScanDataParityTests(TwoDeviceWindowCase):
    POINTS = (-2.0, -0.5, 0.0, 1.25, 3.0)

    def assert_same_scan(self, getters):
        mock = self.run_scan(MOCK, getters, self.POINTS)
        sim = self.run_scan(SIM, getters, self.POINTS)
        self.assertEqual(sim.fixed_level_count, mock.fixed_level_count)
        self.assertEqual(len(sim.level_data_arrays), len(mock.level_data_arrays))
        # NaN equals NaN here: the outer fixed level of a frame has no getter.
        for level, (mock_data, sim_data) in enumerate(zip(mock.level_data_arrays, sim.level_data_arrays)):
            with self.subTest(level=level):
                np.testing.assert_array_equal(sim_data, mock_data)
        return mock

    def test_spectrum_scan_records_identical_data(self):
        mock = self.assert_same_scan(["spectrum", "channel_A", "random_channel"])
        self.assertEqual(mock.fixed_level_count, 1)
        self.assertEqual(mock.level_data_arrays[0].shape, (1, len(self.POINTS), 64))
        self.assertFalse(np.isnan(mock.level_data_arrays[0]).any())
        # The scalars moved to the user level; they are noisy, so equality
        # above means the same random sequence, not just the same setpoints.
        channel_a, random_channel = mock.level_data_arrays[1]
        np.testing.assert_allclose(channel_a, self.POINTS, atol=0.01)
        self.assertEqual(len(set(random_channel.tolist())), len(self.POINTS))

    def test_frame_scan_records_identical_data(self):
        mock = self.assert_same_scan(["frame", "channel_A", "random_channel"])
        self.assertEqual(mock.fixed_level_count, 2)
        self.assertEqual(mock.level_data_arrays[0].shape, (1, len(self.POINTS), 8, 12))
        self.assertFalse(np.isnan(mock.level_data_arrays[0]).any())
        self.assertFalse(np.isnan(mock.level_data_arrays[2]).any())  # the scalars

    def test_scalar_scan_records_identical_data(self):
        mock = self.assert_same_scan(["channel_A", "channel_B", "random_channel"])
        self.assertEqual(mock.level_data_arrays[0].shape, (3, len(self.POINTS)))
        self.assertFalse(np.isnan(mock.level_data_arrays[0]).any())


class ArrayReadoutParityTests(TwoDeviceWindowCase):
    def test_axis_metadata_is_identical(self):
        for name in ("spectrum", "frame"):
            with self.subTest(array=name):
                mock = describe_array_getter(self.logic(MOCK), name, name)
                sim = describe_array_getter(self.logic(SIM), name, name)
                self.assertIsNotNone(mock)
                self.assertEqual(sim, mock)
        self.assertEqual(set(type(self.logic(SIM)).ARRAY_GETTERS), set(type(self.logic(MOCK)).ARRAY_GETTERS))

    def test_array_readouts_are_identical(self):
        for label in (MOCK, SIM):
            self.logic(label).set_channel_A(1.5)
            self.logic(label).set_channel_B(-2.0)
        readouts = {}
        for label in (MOCK, SIM):
            self.simulator(label).reseed(SEED)
            logic = self.logic(label)
            readouts[label] = (np.asarray(logic.get_spectrum()), np.asarray(logic.get_frame()))
        for mock, sim in zip(readouts[MOCK], readouts[SIM]):
            np.testing.assert_array_equal(sim, mock)
        self.assertEqual(readouts[SIM][1].shape, (8, 12))

    def test_setters_return_none_through_the_bridge(self):
        # The mock's setters return the written value; the bridge's return
        # None. The scan engine ignores a device setter's return value.
        self.assertEqual(self.logic(MOCK).set_channel_A(0.5), 0.5)
        self.assertIsNone(self.logic(SIM).set_channel_A(0.5))


class ChannelSetParityTests(TwoDeviceWindowCase):
    """Discovery is in devices/sim_device/tests/test_sim_device_panel.py; the
    router catalog (what other devices may read and write) follows it."""

    def test_router_catalog_is_the_mocks_plus_extras(self):
        catalog = self.window.channels.router_catalog()
        self.assertEqual(set(catalog[SIM]["writable"]), set(catalog[MOCK]["writable"]))
        self.assertEqual(set(catalog[SIM]["readable"]), set(catalog[MOCK]["readable"]) | EXTRA_READOUTS)
        for label in (MOCK, SIM):
            self.assertNotIn("spectrum", catalog[label]["readable"])  # arrays are scan-only


class SetupCaptureTests(TwoDeviceWindowCase):
    def test_snapshot_reads_gain_and_temperature(self):
        # The devices are connected directly, so the manager records are not
        # "connected"; the run is given the widgets the way MainWindow lists
        # equipment without records (as tests/test_zui_bridge.py does).
        window = SimpleNamespace(channels=SimpleNamespace(
            catalog=SimpleNamespace(equipment={label: self.window.equips[label] for label in (MOCK, SIM)}), devices=SimpleNamespace(records=()),
            host=DeviceChannelHost(devices=()),
        ))
        run = SnapshotRun(window, [MOCK, SIM], None, scan_key=object(), lab_folder=self.directory)
        targets = {target.device_id: target for target in run.targets()}
        self.assertEqual(set(targets[SIM].readers), {"gain", "temperature"})
        self.assertEqual(targets[MOCK].skip_reason, SKIP_NO_GETTERS)  # the mock declares none

        snapshot = run.take()
        fields = snapshot["devices"][SIM]["fields"]
        self.assertEqual(fields["gain"], 1)
        self.assertAlmostEqual(fields["temperature"], ROOM_TEMPERATURE_K, delta=0.01)


class DeviceLimitTests(TwoDeviceWindowCase):
    """Phase 2 PR 13: sim_device's channels go through its Runner in the
    channel service (``RunnerProvider``). A sweep point outside the device
    limit is a refused write: that point's readouts are NaN and the scan goes
    on."""

    def test_sweep_point_outside_the_device_limit_is_nan(self):
        logic = self.run_scan(SIM, ["channel_B"], (0.5, 20.0, 1.0))
        data = logic.level_data_arrays[0][0]
        self.assertTrue(np.isnan(data[1]))
        self.assertFalse(np.isnan(data[[0, 2]]).any())
        self.assertAlmostEqual(self.logic(SIM).get_channel_A(), 1.0, delta=0.01)

    def test_other_writes_outside_the_device_limit_are_refused(self):
        result = self.window.channel_service.write(f"{SIM}_channel_A", 20.0, WriteSource.QUEUE)
        self.assertTrue(result.refused)
        self.assertIn("outside device limit", result.reason)

    def test_panel_writes_go_through_the_safety_gate(self):
        panel = self.window.equips[SIM]
        submitted = []
        submit = panel.runner.submit
        panel.runner.submit = lambda operation, *args: submitted.append(operation) or submit(operation, *args)
        self.addCleanup(setattr, panel.runner, "submit", submit)
        refused = panel._submit(Operation.set("channel_A", 20.0, source=Source.PANEL)).result(5)
        self.assertFalse(refused.is_ok)
        self.assertIn("outside device limit", refused.reason)
        self.assertEqual(submitted, [])
        # A scan range does not limit the panel.
        self.window.channels.set_scan_range_limits({(SIM, "channel_A"): (0.0, 0.1)})
        self.assertTrue(panel._submit(Operation.set("channel_A", 0.5, source=Source.PANEL)).result(5).is_ok)
        self.assertEqual([operation.value for operation in submitted], [0.5])


class RunnerProviderGuardTests(TwoDeviceWindowCase):
    """The channel service's Runner calls go through the device manager's
    call guard, as the manager-bound facade callables did (Fable review of
    phase 2 PR 13)."""

    def test_runner_calls_are_counted_in_flight(self):
        manager = self.window.device_manager
        runner = self.window.equips[SIM].runner
        seen = []
        submit = runner.submit

        def spy(operation, priority=None):
            seen.append(manager._records[SIM].in_flight)
            return submit(operation, priority)

        runner.submit = spy
        self.addCleanup(setattr, runner, "submit", submit)
        self.window.channels.service.write(f"{SIM}_channel_A", 0.5, WriteSource.QUEUE)
        self.window.channels.service.read(f"{SIM}_channel_A")
        self.assertEqual(seen, [1, 1])

    def test_closed_admission_refuses_runner_calls(self):
        reservation = self.window.device_manager.begin_shutdown()
        self.addCleanup(reservation.release)
        with self.assertRaisesRegex(Exception, "application shutdown is reserved"):
            self.window.channels.service.write(f"{SIM}_channel_A", 0.5, WriteSource.ROUTER)
        with self.assertRaisesRegex(Exception, "application shutdown is reserved"):
            self.window.channels.service.read(f"{SIM}_channel_A")


@unittest.skipUnless(
    os.environ.get("ZMETER_MEASURE_OVERHEAD") == "1",
    "timing report; set ZMETER_MEASURE_OVERHEAD=1 to run it",
)
class ScanOverheadMeasurement(TwoDeviceWindowCase):
    """Per-point time of a 100-point 1D scan on both devices (printed, never
    asserted: timing differs between PCs)."""

    POINTS = 100
    REPEATS = 3

    def test_report_per_point_overhead(self):
        values = np.linspace(-5.0, 5.0, self.POINTS)
        per_point = {MOCK: [], SIM: []}
        for _repeat in range(self.REPEATS):
            for label in (MOCK, SIM):
                start = time.perf_counter()
                self.run_scan(label, ["channel_A"], values)
                per_point[label].append((time.perf_counter() - start) / self.POINTS)
        mock = statistics.median(per_point[MOCK]) * 1e3
        sim = statistics.median(per_point[SIM]) * 1e3
        print(
            f"\n{self.POINTS}-point 1D scan (set channel_A, read channel_A), median of "
            f"{self.REPEATS}: mock_device {mock:.3f} ms/point, sim_device {sim:.3f} ms/point, "
            f"Runner round trip overhead {sim - mock:+.3f} ms/point"
        )


if __name__ == "__main__":
    unittest.main()
