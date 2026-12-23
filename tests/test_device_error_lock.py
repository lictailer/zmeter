"""A device locked after an error becomes usable again without a restart.

When a device's scan preparation, scan restore, force stop, connect or
disconnect fails, the DeviceManager refuses every later call of that device
with one plain sentence. These tests cover what ends that lock:

* the next successful scan preparation, after a failed scan preparation;
* a reconnect: the manager's own connect/disconnect, or a connect made in the
  device's panel, which the session host reports to the manager;

and that a device that is really removed, or torn down, stays refused.

Fake drivers, mock_device and sim_device only; no instrument is opened.
"""

from __future__ import annotations

import os
import time
import unittest
from types import SimpleNamespace
from unittest import mock

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PyQt6 import QtWidgets

from core.device_command_router import DeviceCommandRouter
from core.device_management.manager import (
    DeviceManager,
    DeviceState,
    DeviceUnavailableError,
)
from core.device_management.registry import DriverRegistry
from tests.test_device_manager import make_config, make_profile, make_registration
from tests.test_session_host import HostTestCase, OldStyleDriver
from zcore.device_config import DeviceEntry
from zcore.session import DeviceStatus

RECONNECT = "Reconnect it from its panel, then try again."


class FakeDevice:
    """One device whose lifecycle steps fail on request."""

    def __init__(self):
        self.failing: set[str] = set()
        self.connected = True
        self.reads = 0

    def step(self, name):
        def run(_instance):
            if name in self.failing:
                raise RuntimeError(f"{name} failed on purpose")
            if name == "connect":
                self.connected = True
                return True
            if name == "disconnect":
                self.connected = False
            return None

        return run

    def read(self):
        self.reads += 1
        return 42

    def registration(self):
        return make_registration(
            stop_scan=self.step("stop_scan"),
            start_scan=self.step("start_scan"),
            force_stop=self.step("force_stop"),
            startup_connect=lambda instance, _connection, _timeout: self.step("connect")(instance),
            disconnect=self.step("disconnect"),
            is_connected=lambda _instance: self.connected,
        )


class ManagerLockTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])

    def setUp(self):
        self.device = FakeDevice()
        self.manager = DeviceManager(
            DriverRegistry((self.device.registration(),)),
            SimpleNamespace(),
        )
        self.manager.load_profile(make_profile(make_config("sr860_0")))

    def read(self):
        return self.manager.invoke("sr860_0", self.manager.generation, self.device.read)

    def view(self):
        return self.manager.snapshot().records[0]

    def assert_refused(self, text):
        reads = self.device.reads
        with self.assertRaises(DeviceUnavailableError) as caught:
            self.read()
        self.assertEqual(str(caught.exception), text)
        self.assertEqual(self.device.reads, reads)  # the device was not called
        self.assertEqual(self.view().state, DeviceState.ERROR)
        return caught.exception

    def fail_step(self, step, call):
        self.device.failing = {step}
        self.assertFalse(call().succeeded)
        self.device.failing = set()

    def test_failed_scan_preparation_is_cleared_by_the_next_successful_one(self):
        self.assertEqual(self.read(), 42)
        self.fail_step("stop_scan", lambda: self.manager.stop_for_scan(("sr860_0",)))
        error = self.assert_refused(
            "sr860_0 had an error when the last scan started. "
            "Start the scan again, or reconnect it from its panel."
        )
        # The router still reports it as an unavailable device.
        self.assertEqual(DeviceCommandRouter._execution_error_code(error), "device_unavailable")
        self.assertIn("stop_scan failed on purpose", self.view().error)
        # The rollback of the failed start does not clear it.
        self.assertTrue(self.manager.start_after_scan(("sr860_0",)).succeeded)
        self.assertTrue(self.manager.force_stop_for_scan(("sr860_0",)).succeeded)
        self.assert_refused(
            "sr860_0 had an error when the last scan started. "
            "Start the scan again, or reconnect it from its panel."
        )
        # A preparation of other devices only does not clear it either.
        self.assertTrue(self.manager.stop_for_scan(()).succeeded)
        self.assertEqual(self.view().state, DeviceState.ERROR)
        # The next scan start prepares the device: usable again.
        self.assertTrue(self.manager.stop_for_scan(("sr860_0",)).succeeded)
        self.assertEqual(self.read(), 42)
        self.assertEqual(self.view().state, DeviceState.DISCONNECTED)
        self.assertIsNone(self.view().error)

    def test_failed_force_stop_or_restore_needs_the_reconnect(self):
        cases = (
            ("force_stop", lambda: self.manager.force_stop_for_scan(("sr860_0",)),
             f"sr860_0 had an error when it was stopped. {RECONNECT}"),
            ("start_scan", lambda: self.manager.start_after_scan(("sr860_0",)),
             f"sr860_0 had an error when the last scan ended. {RECONNECT}"),
        )
        for step, call, text in cases:
            with self.subTest(step=step):
                self.fail_step(step, call)
                self.assert_refused(text)
                # A whole later scan boundary succeeds: still locked.
                self.assertTrue(self.manager.stop_for_scan().succeeded)
                self.assertTrue(self.manager.force_stop_all().succeeded)
                self.assertTrue(self.manager.start_after_scan().succeeded)
                self.assert_refused(text)
                # The panel shows it disconnected: still locked.
                self.device.connected = False
                self.assertFalse(self.manager.device_connected("sr860_0"))
                self.assert_refused(text)
                # Connected again from its panel (reported by the session host).
                self.device.connected = True
                self.assertTrue(self.manager.device_connected("sr860_0"))
                self.assertEqual(self.read(), 42)
                self.assertEqual(self.view().state, DeviceState.CONNECTED)
                self.assertIsNone(self.view().error)

    def test_a_later_failed_preparation_does_not_downgrade_a_force_stop_lock(self):
        text = f"sr860_0 had an error when it was stopped. {RECONNECT}"
        self.fail_step("force_stop", self.manager.force_stop_all)
        self.fail_step("stop_scan", self.manager.stop_for_scan)
        self.assert_refused(text)
        self.assertTrue(self.manager.stop_for_scan().succeeded)
        self.assert_refused(text)

    def test_a_failed_force_stop_after_a_failed_preparation_needs_the_reconnect(self):
        self.fail_step("stop_scan", self.manager.stop_for_scan)
        self.fail_step("force_stop", self.manager.force_stop_all)
        text = f"sr860_0 had an error when it was stopped. {RECONNECT}"
        self.assert_refused(text)
        self.assertTrue(self.manager.stop_for_scan().succeeded)
        self.assert_refused(text)
        self.assertTrue(self.manager.device_connected("sr860_0"))
        self.assertEqual(self.read(), 42)

    def test_manager_connect_and_disconnect_clear_the_lock(self):
        self.fail_step("force_stop", self.manager.force_stop_all)
        self.manager.disconnect_device("sr860_0")
        self.assertEqual(self.view().state, DeviceState.DISCONNECTED)
        self.assertEqual(self.read(), 42)
        self.fail_step("force_stop", self.manager.force_stop_all)
        self.assertTrue(self.manager.connect_device("sr860_0"))
        self.assertEqual(self.view().state, DeviceState.CONNECTED)
        self.assertEqual(self.read(), 42)

    def test_failed_connect_or_disconnect_is_cleared_by_a_panel_connect(self):
        self.device.connected = False
        self.device.failing = {"connect"}
        with self.assertRaisesRegex(RuntimeError, "connect failed on purpose"):
            self.manager.connect_device("sr860_0")
        self.device.failing = set()
        self.assert_refused(f"sr860_0 had an error while connecting. {RECONNECT}")
        self.device.connected = True  # connected in its own panel
        self.assertTrue(self.manager.device_connected("sr860_0"))
        self.assertEqual(self.read(), 42)

        self.device.failing = {"disconnect"}
        with self.assertRaisesRegex(RuntimeError, "disconnect failed on purpose"):
            self.manager.disconnect_device("sr860_0")
        self.device.failing = set()
        self.assert_refused(f"sr860_0 had an error while disconnecting. {RECONNECT}")
        self.assertTrue(self.manager.device_connected("sr860_0"))
        self.assertEqual(self.read(), 42)

    def test_a_removed_or_torn_down_device_stays_refused(self):
        # Locked, then the final teardown: no reconnect report brings it back.
        self.fail_step("stop_scan", self.manager.stop_for_scan)
        self.assertTrue(self.manager.teardown_all().succeeded)
        with self.assertRaisesRegex(DeviceUnavailableError, "manager teardown has begun"):
            self.read()
        self.manager.device_connected("sr860_0")
        self.assertEqual(self.view().state, DeviceState.REMOVED)
        with self.assertRaisesRegex(DeviceUnavailableError, "manager teardown has begun"):
            self.read()

    def test_a_device_being_removed_keeps_the_removed_text_and_its_state(self):
        self.fail_step("force_stop", self.manager.force_stop_all)
        record = self.manager._records["sr860_0"]
        record.removing = True
        with self.assertRaisesRegex(DeviceUnavailableError, "removed or being removed"):
            self.read()
        self.assertTrue(self.manager.device_connected("sr860_0"))
        self.assertTrue(self.manager.stop_for_scan().succeeded)
        self.assertEqual(self.view().state, DeviceState.ERROR)
        record.removing = False
        record.state = DeviceState.REMOVING
        with self.assertRaisesRegex(DeviceUnavailableError, "removed or being removed"):
            self.read()
        self.manager.device_connected("sr860_0")
        self.assertEqual(self.view().state, DeviceState.REMOVING)

    def test_a_failed_teardown_is_not_a_lock(self):
        failing = make_registration(
            terminate=lambda _instance: (_ for _ in ()).throw(RuntimeError("no teardown")),
            stop_scan=lambda _instance: None,
            is_connected=lambda _instance: True,
        )
        manager = DeviceManager(DriverRegistry((failing,)), SimpleNamespace())
        manager.load_profile(make_profile(make_config("device")))
        self.assertFalse(manager.teardown_all().succeeded)
        self.assertEqual(manager.snapshot().records[0].state, DeviceState.ERROR)
        self.assertIsNone(manager._records["device"].locked_after)
        manager.device_connected("device")
        self.assertEqual(manager.snapshot().records[0].state, DeviceState.ERROR)
        with self.assertRaisesRegex(DeviceUnavailableError, "manager teardown has begun"):
            manager.invoke("device", manager.generation, lambda: None)
        # Without the teardown guard the call guard itself still says removed.
        manager._teardown_report = None
        manager._loaded = True
        with self.assertRaisesRegex(DeviceUnavailableError, "removed or being removed"):
            manager.invoke("device", manager.generation, lambda: None)


class PanelReconnectTests(HostTestCase):
    """The session host's panel watch reports a panel connect to the manager."""

    def pump(self, done, what):
        until = time.monotonic() + 5.0
        while time.monotonic() < until:
            self.app.processEvents()
            if done():
                return
            time.sleep(0.002)
        self.fail(f"timed out waiting for {what}")

    def lock_by_force_stop(self, name):
        adapter = self.manager._records[name].adapter
        with mock.patch.object(adapter, "force_stop", side_effect=RuntimeError("stop failed on purpose")):
            self.assertFalse(self.manager.force_stop_for_scan((name,)).succeeded)
        return self.manager.device_instance(name)

    def assert_locked(self, name):
        with self.assertRaises(DeviceUnavailableError) as caught:
            self.manager.invoke(name, self.manager.generation, lambda: 1)
        self.assertEqual(str(caught.exception), f"{name} had an error when it was stopped. {RECONNECT}")

    def test_old_style_panel_reconnect_unlocks(self):
        driver = OldStyleDriver(mode="sync")
        self.make_session(DriverRegistry((driver.registration(),)))
        self.load(DeviceEntry(name="old", driver="old_style"))
        self.host.watch(self.session.observe, interval_ms=60_000)
        self.addCleanup(self.host.stop_watching)
        self.session.connect("old")
        self.session.freeze()
        self.host.probe_old_style()
        panel = self.lock_by_force_stop("old")
        self.host.probe_old_style()  # still connected: no change, still locked
        self.assert_locked("old")
        panel.connected = False  # Disconnect in the panel
        self.host.probe_old_style()
        self.assert_locked("old")
        panel.connected = True  # Connect in the panel
        self.host.probe_old_style()
        self.assertEqual(self.manager.invoke("old", self.manager.generation, lambda: 1), 1)
        self.assertEqual(self.manager.snapshot().records[0].state, DeviceState.CONNECTED)

    def test_mock_device_scan_preparation_retry_unlocks(self):
        self.make_session()
        self.load(DeviceEntry(name="mock", driver="mock_device"))
        self.session.connect("mock")
        self.session.freeze()
        panel = self.manager.device_instance("mock")
        with mock.patch.object(panel, "stop_scan", side_effect=RuntimeError("panel busy")):
            self.assertFalse(self.manager.stop_for_scan(("mock",)).succeeded)
        self.assertTrue(self.manager.start_after_scan(("mock",)).succeeded)  # the rollback
        with self.assertRaises(DeviceUnavailableError) as caught:
            self.manager.invoke("mock", self.manager.generation, panel.logic.get_channel_A)
        self.assertEqual(
            str(caught.exception),
            "mock had an error when the last scan started. "
            "Start the scan again, or reconnect it from its panel.",
        )
        self.assertTrue(self.manager.stop_for_scan(("mock",)).succeeded)
        self.manager.invoke("mock", self.manager.generation, panel.logic.get_channel_A)
        self.assertTrue(self.manager.start_after_scan(("mock",)).succeeded)

    def test_sim_device_panel_reconnect_unlocks(self):
        self.make_session()
        self.load(DeviceEntry(name="sim", driver="sim_device", address="SIM::A"))
        self.host.watch(self.session.observe, interval_ms=60_000)
        self.addCleanup(self.host.stop_watching)
        self.session.connect("sim")
        self.wait_status("sim", DeviceStatus.CONNECTED)
        self.session.freeze()
        self.app.processEvents()
        panel = self.lock_by_force_stop("sim")
        self.assertTrue(self.manager.start_after_scan(("sim",)).succeeded)
        self.app.processEvents()
        self.assert_locked("sim")
        # Disconnect, then Connect in the device's own panel.
        self.assertTrue(panel.disconnect_device())
        self.wait_status("sim", DeviceStatus.DISCONNECTED)
        self.assert_locked("sim")
        self.assertTrue(panel.connect_device("SIM::A", 5.0))
        self.pump(
            lambda: self.manager.snapshot().records[0].state is DeviceState.CONNECTED,
            "the panel connect to reach the manager",
        )
        value = self.manager.invoke("sim", self.manager.generation, panel.logic.get_channel_A)
        self.assertIsInstance(value, float)


if __name__ == "__main__":
    unittest.main()
