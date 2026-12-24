"""The Session on top of DeviceManager through ManagerSessionHost (phase 2 PR 5).

Offscreen Qt with mock_device, sim_device and fake old-style drivers; no
instrument is searched for or opened. sim_device's address fault switches
(``WRONG``, ``NOREPLY``) stand in for a wrong or silent instrument.
"""

from __future__ import annotations

import dataclasses
import os
import time
import unittest
from unittest import mock

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PyQt6 import QtWidgets

from core.device_management.manager import (
    DeviceManager,
    DeviceManagerError,
    DeviceManagerLoadError,
    DeviceMutationBusyError,
)
from core.device_management.models import DriverConfigSpec
from core.device_management.registry import DriverRegistration, DriverRegistry, build_default_registry
from core.device_management.session_host import ManagerSessionHost, device_config_for, runner_of
from core.shared_runtime import RuntimeServices
from zcore.device_config import DeviceConfig, DeviceEntry, ScanChannels
from zcore.events import EventBus, LogEntry
from zcore.session import DeviceStatus, DeviceStatusChanged, Session

WAIT_S = 5.0


class OldStyleWidget(QtWidgets.QWidget):
    def __init__(self, driver):
        super().__init__()
        self.driver = driver
        self.connected = False
        self.connect_calls = 0


class OldStyleDriver:
    """An old-style registration. ``mode``: "sync" connects at once,
    "async" connects after ``polls`` probes, "never" never connects,
    "refuse" returns False."""

    def __init__(self, mode="sync", polls=2, timeout_ms=10_000):
        self.mode = mode
        self.polls = polls
        self.timeout_ms = timeout_ms
        self.built: list[OldStyleWidget] = []
        self.fail_next_build = ""
        self.terminated: list[OldStyleWidget] = []

    def factory(self):
        if self.fail_next_build:
            reason, self.fail_next_build = self.fail_next_build, ""
            raise RuntimeError(reason)
        widget = OldStyleWidget(self)
        self.built.append(widget)
        return widget

    def startup_connect(self, widget, _connection, _timeout_ms):
        widget.connect_calls += 1
        if self.mode == "sync":
            widget.connected = True
            return True
        if self.mode == "refuse":
            return False
        widget.pending = self.polls
        return None

    def is_connected(self, widget):
        if self.mode == "async" and not widget.connected:
            widget.pending -= 1
            widget.connected = widget.pending <= 0
        return widget.connected

    def disconnect(self, widget):
        widget.connected = False

    def terminate(self, widget):
        self.terminated.append(widget)

    def registration(self, driver_id="old_style"):
        return DriverRegistration(
            config_spec=DriverConfigSpec(driver_id=driver_id, connection_fields={}),
            factory=self.factory,
            startup_connect=self.startup_connect,
            connect_timeout_ms=self.timeout_ms,
            disconnect=self.disconnect,
            terminate=self.terminate,
            is_connected=self.is_connected,
        )


class HostTestCase(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])

    def make_session(self, registry=None):
        services = RuntimeServices()
        self.addCleanup(services.shutdown)
        self.manager = DeviceManager(registry or build_default_registry(), services)
        self.addCleanup(self._teardown)
        self.bus = EventBus()
        self.events = []
        self.bus.subscribe(self.events.append, DeviceStatusChanged)
        self.host = ManagerSessionHost(self.manager, bus=self.bus, poll_interval_ms=10)
        self.session = Session(self.host, bus=self.bus)
        return self.session

    def _teardown(self):
        report = self.manager.teardown_all()
        self.app.processEvents()
        self.assertTrue(report.succeeded, report)

    def load(self, *entries):
        self.session.replace(DeviceConfig(devices=tuple(entries)))

    def wait_status(self, name, *statuses):
        until = time.monotonic() + WAIT_S
        while time.monotonic() < until:
            self.app.processEvents()
            if self.session.device(name).status in statuses:
                return self.session.device(name)
            time.sleep(0.002)
        self.fail(f"{name} stayed {self.session.device(name)}; expected one of {statuses}")

    def statuses(self, name):
        return [e.status for e in self.events if e.device == name]


class DeclarativeDeviceTests(HostTestCase):
    def setUp(self):
        self.make_session()

    def test_sim_device_connects_verified_with_its_identity(self):
        self.load(DeviceEntry(name="sim", driver="sim_device", address="SIM::A"))
        runner = runner_of(self.manager.device_instance("sim"))
        self.assertIsNotNone(runner)
        self.assertEqual(runner.name, "sim")
        self.assertIs(runner.bus, self.bus)
        self.session.connect("sim")
        device = self.wait_status("sim", DeviceStatus.CONNECTED)
        self.assertEqual(device.identity, "ZMeter,SimDevice,SIM::A,1.0")
        self.assertEqual(self.statuses("sim"), ["disconnected", "connecting", "connected"])
        self.session.disconnect("sim")
        self.wait_status("sim", DeviceStatus.DISCONNECTED)
        self.assertFalse(runner.is_connected)

    def test_wrong_instrument_then_connect_anyway(self):
        self.load(DeviceEntry(name="sim", driver="sim_device", address="SIM::WRONG"))
        self.session.connect("sim")
        device = self.wait_status("sim", DeviceStatus.WRONG_INSTRUMENT, DeviceStatus.CONNECTED, DeviceStatus.FAILED)
        self.assertEqual(device.status, DeviceStatus.WRONG_INSTRUMENT, device.reason)
        self.assertIn("KEITHLEY", device.reason)
        self.assertEqual(self.session.connect_all(), ())
        self.session.connect("sim", accept_identity=True)
        device = self.wait_status("sim", DeviceStatus.CONNECTED, DeviceStatus.FAILED)
        self.assertEqual(device.status, DeviceStatus.CONNECTED, device.reason)

    def test_no_reply_is_failed(self):
        self.load(DeviceEntry(name="sim", driver="sim_device", address="SIM::NOREPLY"))
        self.session.connect("sim")
        device = self.wait_status("sim", DeviceStatus.FAILED, DeviceStatus.CONNECTED)
        self.assertEqual(device.status, DeviceStatus.FAILED)
        self.assertTrue(device.reason)

    def test_address_change_rebuilds_and_the_next_connect_uses_it(self):
        self.load(DeviceEntry(name="sim", driver="sim_device", address="SIM::WRONG"))
        self.session.connect("sim")
        self.wait_status("sim", DeviceStatus.WRONG_INSTRUMENT)
        first = self.manager.device_instance("sim")
        self.session.set_address("sim", "SIM::B")
        self.assertIsNot(self.manager.device_instance("sim"), first)
        self.assertEqual(self.session.device("sim").status, DeviceStatus.DISCONNECTED)
        self.session.connect("sim")
        device = self.wait_status("sim", DeviceStatus.CONNECTED, DeviceStatus.FAILED)
        self.assertEqual(device.identity, "ZMeter,SimDevice,SIM::B,1.0")

    def test_mock_device_connects_not_verified(self):
        self.load(DeviceEntry(name="mock", driver="mock_device"))
        self.session.connect("mock")
        self.assertEqual(self.session.device("mock").status, DeviceStatus.CONNECTED_NOT_VERIFIED)
        self.assertTrue(self.manager.device_connected("mock"))
        self.session.disconnect("mock")
        self.assertEqual(self.session.device("mock").status, DeviceStatus.DISCONNECTED)
        self.assertFalse(self.manager.device_connected("mock"))

    def test_remove_and_rename_tear_the_device_down(self):
        self.load(
            DeviceEntry(name="sim", driver="sim_device", address="SIM::A"),
            DeviceEntry(name="mock", driver="mock_device"),
        )
        runner = runner_of(self.manager.device_instance("sim"))
        self.session.rename("sim", "probe")
        self.assertEqual(runner_of(self.manager.device_instance("probe")).name, "probe")
        self.assertTrue(runner._closed)  # the old Runner was shut down
        self.session.remove("mock")
        self.assertEqual(tuple(r.device_id for r in self.manager.snapshot().records), ("probe",))
        with self.assertRaises(DeviceManagerError):
            self.manager.device_instance("sim")

    def test_connect_all_with_a_bad_entry_and_a_failure(self):
        self.load(
            DeviceEntry(name="sim", driver="sim_device", address="SIM::A"),
            DeviceEntry(name="nope", driver="no_such_driver", problem="unknown driver 'no_such_driver'"),
            DeviceEntry(name="silent", driver="sim_device", address="SIM::NOREPLY"),
            DeviceEntry(name="mock", driver="mock_device"),
        )
        self.assertEqual(self.session.connect_all(), ("sim", "silent", "mock"))
        self.wait_status("sim", DeviceStatus.CONNECTED)
        self.wait_status("silent", DeviceStatus.FAILED)
        self.assertEqual(self.session.device("mock").status, DeviceStatus.CONNECTED_NOT_VERIFIED)
        self.assertEqual(self.session.unconnected_names(), ("nope", "silent"))


class OldStyleDeviceTests(HostTestCase):
    def make(self, **kwargs):
        self.driver = OldStyleDriver(**kwargs)
        self.make_session(DriverRegistry((self.driver.registration(),)))
        self.load(DeviceEntry(name="old", driver="old_style"))

    def test_async_connect_is_polled_until_connected(self):
        self.make(mode="async", polls=3)
        self.session.connect("old")
        self.assertEqual(self.session.device("old").status, DeviceStatus.CONNECTING)
        self.wait_status("old", DeviceStatus.CONNECTED_NOT_VERIFIED)

    def test_poll_gives_up_after_the_connect_timeout(self):
        self.make(mode="never", timeout_ms=60)
        self.session.connect("old")
        device = self.wait_status("old", DeviceStatus.FAILED)
        self.assertIn("not connected within 0.06 s", device.reason)

    def test_immediate_refusal_is_failed(self):
        self.make(mode="refuse")
        self.session.connect("old")
        self.assertEqual(self.session.device("old").status, DeviceStatus.FAILED)

    def test_every_connect_after_the_first_gets_a_fresh_instance(self):
        self.make(mode="refuse")
        self.session.connect("old")
        self.session.connect("old")
        self.assertEqual(len(self.driver.built), 2)
        self.assertEqual([w.connect_calls for w in self.driver.built], [1, 1])
        self.assertEqual(self.driver.terminated, self.driver.built[:1])

    def test_a_failed_rebuild_is_retried_on_the_next_connect(self):
        self.make(mode="refuse")
        self.session.connect("old")
        self.driver.fail_next_build = "port vanished"
        self.session.connect("old")
        device = self.session.device("old")
        self.assertEqual(device.status, DeviceStatus.FAILED)
        self.assertIn("port vanished", device.reason)
        self.assertEqual(self.manager.snapshot().records, ())
        self.driver.mode = "sync"
        self.session.connect("old")
        self.assertEqual(self.session.device("old").status, DeviceStatus.CONNECTED_NOT_VERIFIED)
        self.session.disconnect("old")
        self.session.remove("old")
        self.assertEqual(self.manager.snapshot().records, ())

    def test_removing_after_a_failed_rebuild_logs_nothing(self):
        self.make(mode="refuse")
        logs = []
        self.bus.subscribe(logs.append, LogEntry)
        self.session.connect("old")
        self.driver.fail_next_build = "port vanished"
        self.session.connect("old")
        self.session.remove("old")
        self.assertEqual(logs, [])

    def test_after_freeze_a_second_connect_is_refused_not_rebuilt(self):
        self.make(mode="refuse")
        self.session.connect("old")
        self.session.freeze()
        self.session.connect("old")
        device = self.session.device("old")
        self.assertEqual(device.status, DeviceStatus.FAILED)
        self.assertIn("own panel", device.reason)
        self.assertEqual(len(self.driver.built), 1)

    def test_a_first_connect_after_freeze_works(self):
        self.make(mode="sync")
        self.session.freeze()
        self.session.connect("old")
        self.assertEqual(self.session.device("old").status, DeviceStatus.CONNECTED_NOT_VERIFIED)

    def test_the_panel_watch_uses_the_manager_only_when_the_flag_changes(self):
        # The watch runs on the GUI thread once a second, also during a scan
        # boundary on a worker thread, so a tick must not need the manager.
        self.make(mode="sync")
        seen = []
        self.host.watch(lambda name, connected, identity: seen.append((name, connected)), interval_ms=60_000)
        self.addCleanup(self.host.stop_watching)
        panel = self.manager.device_instance("old")
        with mock.patch.multiple(
            self.manager,
            device_instance=mock.DEFAULT,
            device_connected=mock.DEFAULT,
            snapshot=mock.DEFAULT,
        ) as manager_calls:
            for _ in range(3):
                self.host.probe_old_style()  # not connected: nothing to report
            self.assertEqual(seen, [])
            for call in manager_calls.values():
                call.assert_not_called()

            panel.connected = True  # the operator connected in the panel
            for _ in range(3):
                self.host.probe_old_style()
            self.assertEqual(seen, [("old", True)])
            manager_calls["device_connected"].assert_called_once_with("old")
            manager_calls["device_instance"].assert_not_called()
            manager_calls["snapshot"].assert_not_called()

            panel.connected = False
            for _ in range(3):
                self.host.probe_old_style()
            self.assertEqual(seen, [("old", True), ("old", False)])
            manager_calls["device_connected"].assert_called_once_with("old")

    def test_a_rebuilt_device_is_watched_through_its_new_instance(self):
        self.make(mode="refuse")
        seen = []
        self.host.watch(lambda name, connected, identity: seen.append((name, connected)), interval_ms=60_000)
        self.addCleanup(self.host.stop_watching)
        self.session.connect("old")
        self.session.connect("old")  # a second connect rebuilds the device
        first, second = self.driver.built
        first.connected = True  # the torn-down instance no longer counts
        self.host.probe_old_style()
        self.assertEqual(seen, [])
        second.connected = True
        self.host.probe_old_style()
        self.assertEqual(seen, [("old", True)])


class BuildFailureTests(HostTestCase):
    def test_every_registered_driver_survives_a_failing_factory(self):
        def explode(*_args, **_kwargs):
            raise RuntimeError("injected build failure")

        registry = build_default_registry()
        broken = DriverRegistry(
            dataclasses.replace(registry.registration(driver_id), factory=explode)
            for driver_id in registry.driver_ids
        )
        self.make_session(broken)
        entries = [DeviceEntry(name=f"d{index}", driver=driver_id) for index, driver_id in enumerate(registry.driver_ids)]
        self.load(*entries)
        for device in self.session.devices():
            with self.subTest(driver=device.driver):
                self.assertEqual(device.status, DeviceStatus.BUILD_FAILED)
                # demo_device is archived: its registration refuses before the factory.
                self.assertTrue(
                    "injected build failure" in device.reason or "unavailable" in device.reason,
                    device.reason,
                )
        self.assertEqual(self.manager.snapshot().records, ())
        self.session.remove("d0")
        self.load()


class ManagerRulesTests(HostTestCase):
    def setUp(self):
        self.driver = OldStyleDriver()
        self.make_session(DriverRegistry((self.driver.registration(),)))

    def config(self, name):
        return device_config_for(DeviceEntry(name=name, driver="old_style"))

    def test_duplicate_build_is_refused(self):
        self.manager.build_device(self.config("a"))
        with self.assertRaises(DeviceManagerError):
            self.manager.build_device(self.config("a"))

    def test_after_freeze_devices_are_only_added_while_idle(self):
        self.manager.build_device(self.config("a"))
        self.manager.freeze()
        self.assertTrue(self.manager.frozen)
        with self.assertRaises(DeviceManagerError):
            self.manager.terminate_device("a")
        with mock.patch.object(self.manager, "_manager_idle_blockers_locked", return_value=("scan running",)):
            with self.assertRaises(DeviceMutationBusyError):
                self.manager.build_device(self.config("b"))
            with self.assertRaises(DeviceMutationBusyError):
                self.manager.set_scan_filters("a", (), None)
        generation = self.manager.snapshot().records[0].generation
        self.manager.build_device(self.config("b"))
        self.assertEqual([r.device_id for r in self.manager.snapshot().records], ["a", "b"])
        # Calls bound before keep working.
        self.assertEqual({r.generation for r in self.manager.snapshot().records}, {generation})
        self.manager.terminate_device("b", undo_build=True)
        self.assertEqual([r.device_id for r in self.manager.snapshot().records], ["a"])
        self.assertIs(self.manager.connect_device("a"), True)
        self.manager.disconnect_device("a")

    def test_per_device_calls_are_refused_after_a_profile_load(self):
        manager = DeviceManager(DriverRegistry((OldStyleDriver().registration(),)), RuntimeServices())
        manager.load_profile(_profile())
        with self.assertRaises(DeviceManagerLoadError):
            manager.build_device(self.config("a"))
        manager.teardown_all()

    def test_device_config_for_maps_address_and_channels(self):
        entry = DeviceEntry(
            name="x",
            driver="old_style",
            address="GPIB0::4::INSTR",
            scan_channels=ScanChannels(control=("a",), readout=None),
        )
        config = device_config_for(entry)
        self.assertEqual(config.id, "x")
        self.assertEqual(dict(config.connection), {"address": "GPIB0::4::INSTR"})
        self.assertEqual(config.scan_channels.setters, ("a",))
        self.assertIsNone(config.scan_channels.getters)
        self.assertEqual(dict(device_config_for(DeviceEntry(name="y", driver="d")).connection), {})


def _profile():
    from pathlib import Path

    from core.device_management.models import ProfileConfig, ProfilePaths

    root = Path(__file__).resolve().parents[1]
    return ProfileConfig(
        schema_version=1,
        profile="session-host-test",
        paths=ProfilePaths(save=root / "data", backup=None),
        devices=(),
        source_path=root / "session-host-test.json",
        repository_root=root,
    )


if __name__ == "__main__":
    unittest.main()
