"""Tests for zcore.session.Session with a fake host (phase 2 PR 5).

Qt-free: the host here records calls and hands the test the report
callbacks, so each status change can be checked in order.
"""

from __future__ import annotations

import json
import tempfile
import threading
import unittest
from pathlib import Path

from tests.fake_channel_host import FakeChannelHost, FakeDevice
from zcore.device_config import DeviceConfig, DeviceEntry, DriverInfo, load_device_config
from zcore.events import ERROR, WARNING, EventBus, LogEntry
from zcore.scan_settings import ControlChannel, DeviceChannels, ReadoutChannel
from zcore.session import (
    DeviceListChanged,
    DeviceStatus,
    DeviceStatusChanged,
    Session,
    SessionError,
    SessionFrozen,
)


class FakeHost:
    """Records every call. ``connect``/``disconnect`` keep the report for the
    test unless ``sync`` holds a status to report at once."""

    def __init__(self):
        self.calls: list[tuple] = []
        self.forgotten = []
        self.built: set[str] = set()
        self.fail_build: dict[str, str] = {}
        self.fail_terminate: set[str] = set()
        self.fail_connect: dict[str, str] = {}
        self.sync: dict[str, tuple] = {}
        self.reports: dict[str, list] = {}
        self.frozen = False
        self.channels = FakeChannelHost()

    def build(self, entry):
        self.calls.append(("build", entry.name, entry.address))
        if entry.name in self.fail_build:
            raise RuntimeError(self.fail_build[entry.name])
        self.built.add(entry.name)
        self.channels.devices[entry.name] = FakeDevice()

    def terminate(self, name):
        self.calls.append(("terminate", name))
        self.built.discard(name)
        self.channels.devices.pop(name, None)
        if name in self.fail_terminate:
            raise RuntimeError("stuck")

    def connect(self, entry, accept_identity, report):
        self.calls.append(("connect", entry.name, accept_identity))
        if entry.name in self.fail_connect:
            raise RuntimeError(self.fail_connect[entry.name])
        self.reports.setdefault(entry.name, []).append(report)
        if entry.name in self.sync:
            report(*self.sync[entry.name])

    def disconnect(self, name, report):
        self.calls.append(("disconnect", name))
        self.reports.setdefault(name, []).append(report)

    def freeze(self, order=()):
        self.calls.append(("freeze",))
        self.frozen = True
        self.order = order

    def rename_saved_settings(self, name, new_name):
        pass

    def forget_saved_settings(self, name):
        self.forgotten.append(name)

    def update_scan_channels(self, entry):
        self.calls.append(("update_scan_channels", entry.name, entry.scan_channels))
        ticks = entry.scan_channels
        self.channels.setter_filters[entry.name] = None if ticks is None else ticks.control
        self.channels.getter_filters[entry.name] = None if ticks is None else ticks.readout

    def channel_info(self, name):
        device = self.channels.devices[name]
        return DeviceChannels(
            controls=tuple(ControlChannel(n, "V", (-10.0, 10.0), "") for n in device.controls),
            readouts=tuple(ReadoutChannel(n, "V") for n in device.readouts),
        )

    def channel_host(self):
        return self.channels

    def last_report(self, name):
        return self.reports[name][-1]


DRIVERS = (DriverInfo("mock_device"), DriverInfo("sim_device"), DriverInfo("sr860"))


def config(*entries):
    return DeviceConfig(devices=tuple(entries))


def entry(name, driver="mock_device", address="", problem=""):
    return DeviceEntry(name=name, driver=driver, address=address, problem=problem)


class SessionTestCase(unittest.TestCase):
    def setUp(self):
        self.host = FakeHost()
        self.bus = EventBus()
        self.events: list = []
        self.bus.subscribe(self.events.append)
        self.session = Session(self.host, bus=self.bus, drivers=[d.driver_id for d in DRIVERS])

    def statuses(self, name=None):
        return [
            (e.device, e.status)
            for e in self.events
            if isinstance(e, DeviceStatusChanged) and (name is None or e.device == name)
        ]

    def logs(self, level=None):
        return [e for e in self.events if isinstance(e, LogEntry) and (level is None or e.level == level)]

    def status(self, name):
        return self.session.device(name).status


class LoadAndListTests(SessionTestCase):
    def test_replace_builds_valid_entries_and_lists_bad_ones(self):
        self.session.replace(
            config(entry("a"), entry("bad", problem="unknown driver 'x'"), entry("b", driver="sr860"))
        )
        self.assertEqual(self.session.names, ("a", "bad", "b"))
        self.assertEqual([c for c in self.host.calls if c[0] == "build"], [("build", "a", ""), ("build", "b", "")])
        self.assertEqual(self.status("a"), DeviceStatus.DISCONNECTED)
        self.assertEqual(self.status("bad"), DeviceStatus.BUILD_FAILED)
        self.assertEqual(self.session.device("bad").reason, "unknown driver 'x'")
        self.assertFalse(self.session.dirty)
        self.assertNotIn("connect", [c[0] for c in self.host.calls])
        self.assertIsInstance(self.events[-1], DeviceListChanged)
        self.assertEqual(self.events[-1].names, ("a", "bad", "b"))

    def test_a_build_exception_is_build_failed_and_logged(self):
        self.host.fail_build["b"] = "no such port"
        self.session.replace(config(entry("a"), entry("b"), entry("c")))
        self.assertEqual(self.status("b"), DeviceStatus.BUILD_FAILED)
        self.assertEqual(self.session.device("b").reason, "no such port")
        self.assertEqual(self.status("c"), DeviceStatus.DISCONNECTED)
        self.assertEqual(len(self.logs(ERROR)), 1)
        with self.assertRaises(SessionError):
            self.session.connect("b")

    def test_replace_terminates_the_old_list_first(self):
        self.session.replace(config(entry("a"), entry("bad", problem="x")))
        self.host.calls.clear()
        self.session.replace(config(entry("c")))
        self.assertEqual(self.host.calls, [("terminate", "a"), ("build", "c", "")])
        self.assertEqual(self.session.names, ("c",))

    def test_add_uses_the_default_name_and_marks_dirty(self):
        self.session.replace(config(entry("mock_device_0")))
        view = self.session.add("mock_device")
        self.assertEqual(view.name, "mock_device_1")
        self.assertEqual(view.status, DeviceStatus.DISCONNECTED)
        self.assertTrue(self.session.dirty)
        self.assertEqual(self.session.add("sr860", address="GPIB0::4::INSTR").name, "sr860_0")
        self.assertEqual(self.session.device("sr860_0").address, "GPIB0::4::INSTR")

    def test_add_refuses_unknown_driver_and_taken_or_bad_names(self):
        self.session.add("mock_device", name="a")
        for driver, name in (("nope", None), ("mock_device", "a"), ("mock_device", "has space")):
            with self.subTest(driver=driver, name=name):
                with self.assertRaises(SessionError):
                    self.session.add(driver, name=name)
        self.assertEqual(self.session.names, ("a",))

    def test_remove_terminates_and_ignores_late_reports(self):
        self.session.replace(config(entry("a"), entry("b")))
        self.session.connect("a")
        report = self.host.last_report("a")
        self.session.remove("a")
        self.assertIn(("terminate", "a"), self.host.calls)
        report(DeviceStatus.CONNECTED)
        self.assertEqual(self.session.names, ("b",))
        self.assertNotIn(("a", "connected"), self.statuses("a"))

    def test_removing_a_bad_entry_does_not_call_the_host(self):
        self.session.replace(config(entry("bad", problem="x")))
        self.session.remove("bad")
        self.assertNotIn("terminate", [c[0] for c in self.host.calls])

    def test_a_failed_teardown_is_logged_and_the_device_is_still_removed(self):
        self.host.fail_terminate.add("a")
        self.session.replace(config(entry("a")))
        self.session.remove("a")
        self.assertEqual(self.session.names, ())
        self.assertIn("Teardown of a failed", self.logs(ERROR)[-1].message)

    def test_a_new_device_starts_without_the_settings_of_a_removed_one(self):
        self.session.replace(config(entry("a")))
        self.assertEqual(self.host.forgotten, [])  # a loaded list keeps its settings
        name = self.session.add(self.session.device("a").driver).name
        self.assertEqual(self.host.forgotten, [name])

    def test_rename_rebuilds_under_the_new_name(self):
        self.session.replace(config(entry("a")))
        self.host.calls.clear()
        view = self.session.rename("a", "probe")
        self.assertEqual(view.name, "probe")
        self.assertEqual(self.host.calls, [("terminate", "a"), ("build", "probe", "")])
        self.assertEqual(self.session.names, ("probe",))
        self.assertTrue(self.session.dirty)

    def test_rename_and_set_address_are_refused_while_live_or_invalid(self):
        self.session.replace(config(entry("a"), entry("bad", problem="x")))
        self.session.connect("a")
        with self.assertRaises(SessionError):
            self.session.rename("a", "b")
        with self.assertRaises(SessionError):
            self.session.set_address("a", "GPIB0::1::INSTR")
        self.host.last_report("a")(DeviceStatus.CONNECTED)
        with self.assertRaises(SessionError):
            self.session.set_address("a", "GPIB0::1::INSTR")
        with self.assertRaises(SessionError):
            self.session.rename("bad", "good")
        with self.assertRaises(SessionError):
            self.session.set_address("bad", "x")

    def test_set_address_rebuilds_and_clears_a_wrong_instrument(self):
        self.session.replace(config(entry("a", address="GPIB0::1::INSTR")))
        self.session.connect("a")
        self.host.last_report("a")(DeviceStatus.WRONG_INSTRUMENT, "wrong instrument: answered 'X'")
        self.host.calls.clear()
        view = self.session.set_address("a", "GPIB0::2::INSTR")
        self.assertEqual(self.host.calls, [("terminate", "a"), ("build", "a", "GPIB0::2::INSTR")])
        self.assertEqual(view.status, DeviceStatus.DISCONNECTED)
        self.assertEqual(view.reason, "")
        self.host.calls.clear()
        self.session.set_address("a", "GPIB0::2::INSTR")
        self.assertEqual(self.host.calls, [])


class ConnectTests(SessionTestCase):
    def test_connect_reports_connecting_then_the_outcome(self):
        self.session.replace(config(entry("a")))
        self.events.clear()
        self.session.connect("a")
        self.assertEqual(self.status("a"), DeviceStatus.CONNECTING)
        self.host.last_report("a")(DeviceStatus.CONNECTED, "", "Stanford_Research_Systems,SR860")
        device = self.session.device("a")
        self.assertEqual(device.status, DeviceStatus.CONNECTED)
        self.assertEqual(device.identity, "Stanford_Research_Systems,SR860")
        self.assertEqual(self.statuses(), [("a", "connecting"), ("a", "connected")])
        self.assertEqual(self.session.connected_names(), ("a",))

    def test_a_synchronous_report_is_published_after_connecting(self):
        self.host.sync["a"] = (DeviceStatus.CONNECTED_NOT_VERIFIED,)
        self.session.replace(config(entry("a")))
        self.events.clear()
        self.session.connect("a")
        self.assertEqual(self.statuses(), [("a", "connecting"), ("a", "connected (not verified)")])

    def test_connect_is_refused_while_connecting_or_connected(self):
        self.session.replace(config(entry("a")))
        self.session.connect("a")
        with self.assertRaises(SessionError):
            self.session.connect("a")
        self.host.last_report("a")(DeviceStatus.CONNECTED)
        with self.assertRaises(SessionError):
            self.session.connect("a")
        with self.assertRaises(SessionError):
            self.session.connect("nobody")

    def test_a_host_exception_is_failed(self):
        self.host.fail_connect["a"] = "port busy"
        self.session.replace(config(entry("a")))
        self.session.connect("a")
        self.assertEqual(self.status("a"), DeviceStatus.FAILED)
        self.assertEqual(self.session.device("a").reason, "port busy")

    def test_connect_all_starts_in_order_and_one_failure_does_not_stop_the_rest(self):
        self.host.fail_connect["b"] = "no answer"
        self.session.replace(
            config(entry("a"), entry("b"), entry("bad", problem="x"), entry("c"), entry("d"))
        )
        self.session.connect("d")
        self.host.last_report("d")(DeviceStatus.CONNECTED)
        self.host.calls.clear()
        started = self.session.connect_all()
        self.assertEqual(started, ("a", "b", "c"))
        self.assertEqual([c[1] for c in self.host.calls if c[0] == "connect"], ["a", "b", "c"])
        self.assertEqual(self.status("b"), DeviceStatus.FAILED)
        self.assertEqual(self.status("c"), DeviceStatus.CONNECTING)
        # A failed device is tried again by the next Connect all.
        self.host.fail_connect.clear()
        self.assertEqual(self.session.connect_all(), ("b",))

    def test_connect_all_leaves_a_wrong_instrument_alone(self):
        self.session.replace(config(entry("a")))
        self.session.connect("a")
        self.host.last_report("a")(DeviceStatus.WRONG_INSTRUMENT, "wrong instrument")
        self.assertEqual(self.session.connect_all(), ())

    def test_retry_after_a_wrong_instrument_is_the_checked_connect(self):
        self.session.replace(config(entry("a", address="GPIB0::5::INSTR")))
        self.session.connect("a")
        self.host.last_report("a")(DeviceStatus.WRONG_INSTRUMENT, "wrong instrument")
        builds = [c for c in self.host.calls if c[0] == "build"]
        self.session.connect("a")  # Retry: same address, the identity is checked again
        self.assertEqual(self.host.calls[-1], ("connect", "a", False))
        self.assertEqual([c for c in self.host.calls if c[0] == "build"], builds)  # not rebuilt
        self.assertEqual(self.session.device("a").address, "GPIB0::5::INSTR")
        self.assertEqual(self.status("a"), DeviceStatus.CONNECTING)
        self.assertEqual(self.session.device("a").reason, "")  # the old reason is gone
        self.assertEqual(self.logs(WARNING), [])  # no override was logged
        self.host.last_report("a")(DeviceStatus.WRONG_INSTRUMENT, "wrong instrument")
        self.assertEqual(self.status("a"), DeviceStatus.WRONG_INSTRUMENT)
        self.session.connect("a")
        self.host.last_report("a")(DeviceStatus.CONNECTED, "", "the right one")
        self.assertEqual(self.status("a"), DeviceStatus.CONNECTED)
        self.assertEqual(self.session.device("a").identity, "the right one")

    def test_connect_anyway_is_logged_and_passed_to_the_host(self):
        self.session.replace(config(entry("a")))
        self.session.connect("a")
        self.host.last_report("a")(DeviceStatus.WRONG_INSTRUMENT, "wrong instrument")
        self.session.connect("a", accept_identity=True)
        self.assertEqual(self.host.calls[-1], ("connect", "a", True))
        self.assertIn("Connect anyway", self.logs(WARNING)[-1].message)

    def test_a_report_from_an_earlier_attempt_is_ignored(self):
        self.session.replace(config(entry("a")))
        self.session.connect("a")
        first = self.host.last_report("a")
        first(DeviceStatus.FAILED, "timeout")
        self.session.connect("a")
        first(DeviceStatus.CONNECTED)
        self.assertEqual(self.status("a"), DeviceStatus.CONNECTING)
        self.host.last_report("a")(DeviceStatus.CONNECTED)
        self.assertEqual(self.status("a"), DeviceStatus.CONNECTED)

    def test_a_repeated_report_is_published_once(self):
        self.session.replace(config(entry("a")))
        self.session.connect("a")
        self.events.clear()
        report = self.host.last_report("a")
        report(DeviceStatus.CONNECTED)
        report(DeviceStatus.CONNECTED)
        self.assertEqual(self.statuses(), [("a", "connected")])

    def test_disconnect_and_disconnect_all(self):
        self.session.replace(config(entry("a"), entry("b"), entry("c")))
        self.session.connect_all()
        self.host.last_report("a")(DeviceStatus.CONNECTED)
        with self.assertRaises(SessionError):
            self.session.disconnect("nobody")
        self.session.disconnect("a")
        self.host.last_report("a")(DeviceStatus.DISCONNECTED)
        self.assertEqual(self.status("a"), DeviceStatus.DISCONNECTED)
        with self.assertRaises(SessionError):
            self.session.disconnect("a")
        self.assertEqual(self.session.disconnect_all(), ("b", "c"))
        # The connect reports of b and c are now stale.
        self.host.reports["b"][0](DeviceStatus.CONNECTED)
        self.assertEqual(self.status("b"), DeviceStatus.CONNECTING)
        self.host.last_report("b")(DeviceStatus.DISCONNECTED)
        self.assertEqual(self.session.unconnected_names(), ("a", "b", "c"))

    def test_reports_from_other_threads_are_published(self):
        self.session.replace(config(entry("a"), entry("b")))
        self.session.connect_all()
        threads = [
            threading.Thread(target=self.host.last_report(name), args=(DeviceStatus.CONNECTED,))
            for name in ("a", "b")
        ]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        self.assertEqual(self.session.connected_names(), ("a", "b"))
        self.assertEqual(sorted(self.statuses()[-2:]), [("a", "connected"), ("b", "connected")])

    def test_a_subscriber_that_calls_back_keeps_the_event_order(self):
        self.session.replace(config(entry("a"), entry("b")))
        self.events.clear()

        def chain(event):
            if isinstance(event, DeviceStatusChanged) and event.device == "a" and event.status == "connected":
                self.session.connect("b")

        self.bus.subscribe(chain, DeviceStatusChanged)
        self.session.connect("a")
        self.host.last_report("a")(DeviceStatus.CONNECTED)
        self.assertEqual(self.statuses(), [("a", "connecting"), ("a", "connected"), ("b", "connecting")])


class OrderTests(SessionTestCase):
    def test_a_connected_device_moves_and_the_host_hears_nothing(self):
        self.session.replace(config(entry("a"), entry("b"), entry("c")))
        self.session.connect("a")
        self.host.last_report("a")(DeviceStatus.CONNECTED)
        calls = list(self.host.calls)
        self.events.clear()
        self.assertEqual(self.session.move("a", 1), 1)
        self.assertEqual(self.session.names, ("b", "a", "c"))
        self.assertEqual(self.session.device("a").status, DeviceStatus.CONNECTED)
        self.assertEqual(self.host.calls, calls)
        self.assertEqual([type(e) for e in self.events], [DeviceListChanged])
        self.assertTrue(self.session.dirty)

    def test_a_move_stops_at_the_ends(self):
        self.session.replace(config(entry("a"), entry("b"), entry("c")))
        self.assertEqual(self.session.move("a", -1), 0)
        self.assertFalse(self.session.dirty)
        self.assertEqual(self.session.move("a", 9), 2)
        self.assertEqual(self.session.names, ("b", "c", "a"))
        with self.assertRaisesRegex(SessionError, "no device named 'd'"):
            self.session.move("d", 1)

    def test_a_bad_entry_with_a_repeated_name_moves_by_its_position(self):
        self.session.replace(config(entry("a"), entry("a", problem="repeated"), entry("b")))
        self.assertEqual(self.session.move("a", 1, index=1), 2)
        self.assertEqual([d.entry.problem for d in self.session.devices()], ["", "", "repeated"])

    def test_the_order_is_saved_and_goes_to_the_host_at_freeze(self):
        self.session.replace(config(entry("a"), entry("b"), entry("c"), entry("bad", problem="no driver")))
        self.session.move("c", -2)
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "device_config.json"
            self.session.save(path)
            loaded = load_device_config(path, DRIVERS)
        self.assertEqual([d.name for d in loaded.devices], ["c", "a", "b", "bad"])
        self.session.freeze()
        self.assertEqual(self.host.order, ("c", "a", "b"))
        with self.assertRaisesRegex(SessionError, "after Enter ZMeter devices can only be added"):
            self.session.move("c", 1)


class FreezeAndSaveTests(SessionTestCase):
    def test_after_freeze_devices_are_only_added_and_connections_stay(self):
        self.session.replace(config(entry("a"), entry("b")))
        self.session.freeze()
        self.assertTrue(self.session.frozen)
        self.assertTrue(self.host.frozen)
        self.assertIsInstance(self.events[-1], SessionFrozen)
        self.assertEqual(self.events[-1].names, ("a", "b"))
        for call in (
            lambda: self.session.remove("a"),
            lambda: self.session.rename("a", "c"),
            lambda: self.session.set_address("a", "x"),
            lambda: self.session.replace(config()),
        ):
            with self.assertRaisesRegex(SessionError, "after Enter ZMeter devices can only be added"):
                call()
        self.assertEqual(self.session.names, ("a", "b"))
        self.session.connect("a")
        self.host.last_report("a")(DeviceStatus.CONNECTED)
        self.session.disconnect("a")
        self.session.freeze()  # a second freeze does nothing
        self.assertEqual(self.host.calls.count(("freeze",)), 1)

    def test_save_writes_every_entry_and_clears_dirty(self):
        self.session.replace(config(entry("a", address="GPIB0::3::INSTR")))
        self.session.add("sr860", address="TCPIP0::10.0.0.2::INSTR")
        self.assertTrue(self.session.dirty)
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "device_config.json"
            self.session.save(path)
            self.assertFalse(self.session.dirty)
            loaded = load_device_config(path, DRIVERS)
            raw = json.loads(path.read_text(encoding="utf-8"))
        self.assertEqual([d.name for d in loaded.devices], ["a", "sr860_0"])
        self.assertEqual(loaded.devices[1].address, "TCPIP0::10.0.0.2::INSTR")
        self.assertIn("devices", raw)

    def test_config_keeps_bad_entries(self):
        bad = entry("bad", problem="unknown driver 'x'")
        self.session.replace(config(entry("a"), bad))
        self.assertEqual(self.session.config().devices[1], bad)


if __name__ == "__main__":
    unittest.main()


class ReplaceOptionsTests(SessionTestCase):
    def test_replace_reports_progress_and_can_mark_the_list_dirty(self):
        seen = []
        self.session.replace(config(entry("a"), entry("b")), dirty=True,
                             progress=lambda i, n, name: seen.append((i, n, name)))
        self.assertEqual(seen, [(0, 2, "a"), (1, 2, "b")])
        self.assertTrue(self.session.dirty)
        self.session.replace(config(entry("c")))
        self.assertFalse(self.session.dirty)

    def test_a_late_report_for_a_replaced_device_is_ignored(self):
        self.session.replace(config(entry("a")))
        self.session.connect("a")
        report = self.host.reports["a"][-1]
        self.session.replace(config(entry("a")))
        report(DeviceStatus.CONNECTED, "", "old")
        self.assertEqual(self.status("a"), DeviceStatus.DISCONNECTED)


class ObserveTests(SessionTestCase):
    """Connects and disconnects made in a device's own panel (phase 2 PR 6)."""

    def setUp(self):
        super().setUp()
        self.session.replace(config(entry("a"), entry("bad", problem="x")))

    def test_panel_connect_and_disconnect_are_followed(self):
        self.session.observe("a", True)
        self.assertEqual(self.status("a"), DeviceStatus.CONNECTED_NOT_VERIFIED)
        self.session.observe("a", True, "MODEL-7")
        self.assertEqual(self.status("a"), DeviceStatus.CONNECTED)
        self.assertEqual(self.session.device("a").identity, "MODEL-7")
        count = len(self.statuses("a"))
        self.session.observe("a", True)  # nothing new: no event
        self.assertEqual(len(self.statuses("a")), count)
        self.session.observe("a", False)
        self.assertEqual(self.status("a"), DeviceStatus.DISCONNECTED)
        self.assertEqual(self.session.device("a").identity, "")

    def test_ignored_while_a_session_connect_runs_and_for_unbuilt_or_unknown(self):
        self.session.connect("a")
        self.session.observe("a", False)
        self.assertEqual(self.status("a"), DeviceStatus.CONNECTING)
        self.session.observe("bad", True)
        self.assertEqual(self.status("bad"), DeviceStatus.BUILD_FAILED)
        self.session.observe("nobody", True)

    def test_an_earlier_session_outcome_after_an_observation_is_ignored(self):
        self.session.connect("a")
        report = self.host.reports["a"][-1]
        report(DeviceStatus.CONNECTED, "", "X")
        self.session.disconnect("a")
        disconnect_report = self.host.reports["a"][-1]
        self.session.observe("a", False)  # the panel's disconnect is seen first
        self.assertEqual(self.status("a"), DeviceStatus.DISCONNECTED)
        report(DeviceStatus.CONNECTED, "", "late")
        disconnect_report(DeviceStatus.FAILED, "late")
        self.assertEqual(self.status("a"), DeviceStatus.DISCONNECTED)

    def test_a_failed_device_that_the_panel_connects_becomes_connected(self):
        self.session.connect("a")
        self.host.reports["a"][-1](DeviceStatus.FAILED, "timeout")
        self.session.observe("a", False)
        self.assertEqual(self.status("a"), DeviceStatus.FAILED)
        self.session.observe("a", True)
        self.assertEqual(self.status("a"), DeviceStatus.CONNECTED_NOT_VERIFIED)
