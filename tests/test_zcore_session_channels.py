"""SessionChannels and the Session after Enter ZMeter (phase 2 PR 17,
ADR 006 section 10). No Qt, no device manager, no hardware."""

from __future__ import annotations

import tempfile
import threading
import unittest
from pathlib import Path

from zcore.channels.in_use import RunningWork
from tests.fake_channel_host import FakeChannelHost, FakeConsumer, FakeDevice
from tests.test_zcore_session import DRIVERS, FakeHost, config, entry
from zcore.channels.catalog import (
    CatalogChanged,
    DeviceCatalogBusyError,
    DeviceCatalogReferenceError,
    DeviceCatalogRollbackError,
)
from zcore.channels.results import WriteSource
from zcore.channels.session_channels import SessionChannels, ticked_channels
from zcore.device_config import ScanChannels, ScanRange
from zcore.events import EventBus
from zcore.session import DeviceListChanged, DeviceStatus, ScanSettingsChanged, Session, SessionError


class SessionChannelsTestCase(unittest.TestCase):
    def setUp(self):
        self.host = FakeChannelHost({"a": FakeDevice(), "b": FakeDevice()})
        self.events: list = []
        bus = EventBus()
        bus.subscribe(self.events.append)
        self.channels = SessionChannels(self.host, bus=bus)
        self.addCleanup(self.channels.close)
        self.consumer = self.channels.consumer = FakeConsumer()

    def map_artificial(self, x="a_A", y="b_A"):
        pair = self.channels.artificial.entries[0].channel
        pair.RAMP_INTER_STEP_DELAY_S = 0.0
        pair.apply_configuration(
            original_channel_x_name=x,
            original_channel_y_name=y,
            artificial_channel_x_name="n",
            artificial_channel_y_name="E",
            coordinate_pairs=pair.coordinate_pairs,
            original_channel_x_limits=(-10.0, 10.0),
            original_channel_y_limits=(-10.0, 10.0),
        )


class CatalogTests(SessionChannelsTestCase):
    def test_the_catalog_lists_devices_and_virtual_channels(self):
        catalog = self.channels.catalog
        self.assertEqual(catalog.setter_channels["a"], ("A", "B"))
        self.assertEqual(catalog.getter_channels["b"], ("A", "X"))
        self.assertEqual(catalog.setter_channels["artificial_channel"], ("n", "E"))
        self.assertIn("wait", catalog.setter_channels["default"])
        self.assertNotIn("compensated_source", catalog.setter_channels)
        self.assertEqual(self.host.bound[0], ("a", 1))  # device calls go through the host

    def test_copies_do_not_reach_the_catalog(self):
        self.channels.control_channels()["a"].append("local")
        self.channels.router_catalog()["a"]["writable"].append("local")
        self.assertEqual(self.channels.catalog.setter_channels["a"], ("A", "B"))
        self.assertEqual(self.channels.router_catalog()["a"]["writable"], ["A", "B"])

    def test_ticks_decide_what_scans_may_use(self):
        calls = {"A": None, "B": None}
        self.assertEqual(set(ticked_channels(calls, None)), {"A", "B"})
        self.assertEqual(set(ticked_channels(calls, ("set_A", "gone"))), {"A"})
        self.assertEqual(ticked_channels(calls, ()), {})

        self.host.setter_filters["a"] = ("B",)
        self.host.getter_filters["b"] = ()
        self.channels.refresh()
        self.assertEqual(self.channels.catalog.setter_channels["a"], ("B",))
        self.assertEqual(self.channels.catalog.getter_channels["b"], ())
        with self.assertRaises(KeyError):
            self.channels.service.write("a_A", 1.0)

    def test_array_readouts_are_not_offered_to_the_router(self):
        self.host.arrays = frozenset({"X"})
        self.channels.refresh()
        self.assertEqual(self.channels.router_catalog()["a"]["readable"], ["A"])
        self.assertEqual(self.channels.readout_channels()["a"], ["A", "X"])

    def test_the_longest_device_name_wins(self):
        self.host.devices["a_A"] = FakeDevice(controls=("B",))
        self.channels.refresh()
        self.channels.service.write("a_A_B", 2.0)
        self.assertEqual(self.host.devices["a_A"].values, {"B": 2.0})
        self.assertEqual(self.channels.device_of("a_A_B"), "a_A")
        self.assertEqual(self.channels.device_of("a_A"), "a")
        self.assertEqual(self.channels.device_of("gone_dev_ch"), "gone_dev")
        self.assertEqual(self.channels.device_logic("a_A_B"), (self.host.devices["a_A"], "B"))
        self.assertIsNone(self.channels.device_logic("gone_ch"))

    def test_scan_ranges_limit_scans_and_not_the_window(self):
        self.channels.set_scan_range_limits({("a", "A"): (-1.0, 1.0), ("gone", "A"): (0.0, 1.0)})
        self.assertEqual(dict(self.channels.catalog.active_scan_range_limits), {("a", "A"): (-1.0, 1.0)})
        self.assertTrue(self.channels.service.write("a_A", 5.0, WriteSource.SCAN).refused)
        self.assertTrue(self.channels.service.write("a_A", 0.5, WriteSource.SCAN).written)
        # A device that comes back finds its range again.
        self.host.devices["gone"] = FakeDevice()
        self.channels.refresh()
        self.assertIn(("gone", "A"), self.channels.catalog.active_scan_range_limits)


class ReplacementTests(SessionChannelsTestCase):
    def test_a_replacement_is_announced_after_the_windows_took_it(self):
        self.host.devices["c"] = FakeDevice()
        catalog = self.channels.refresh()
        self.assertIs(self.channels.catalog, catalog)
        self.assertIn("c", catalog.equipment)
        self.assertEqual(self.consumer.calls, ["prepare", "install", "finish"])
        self.assertEqual(self.events[-1], CatalogChanged(catalog))

    def test_busy_devices_or_windows_refuse_it(self):
        before = self.channels.catalog
        self.host.busy = ("device teardown in progress",)
        self.consumer.busy = ("scan running",)
        self.assertEqual(self.channels.blockers(), ("device teardown in progress", "scan running"))
        for call in (
            self.channels.refresh,
            lambda: self.channels.change_artificial(self.fail),
            lambda: self.channels.change_compensation(self.fail),
        ):
            with self.assertRaises(DeviceCatalogBusyError):
                call()
        self.assertIs(self.channels.catalog, before)
        self.assertEqual(self.consumer.calls, [])

    def test_only_the_owner_thread_may_replace(self):
        raised = []

        def replace():
            try:
                self.channels.refresh()
            except RuntimeError as error:
                raised.append(str(error))

        worker = threading.Thread(target=replace)
        worker.start()
        worker.join(5)
        self.assertEqual(len(raised), 1)
        self.assertIn("UI thread", raised[0])

    def test_a_channel_still_in_use_refuses_it(self):
        before = self.channels.catalog
        self.consumer.used["b_B"] = "Scan list 'probe': level0"
        self.host.setter_filters["b"] = ("A",)
        with self.assertRaises(DeviceCatalogReferenceError) as caught:
            self.channels.refresh()
        self.assertEqual(caught.exception.references, ("Scan list 'probe': level0",))
        self.assertIs(self.channels.catalog, before)
        self.assertEqual(self.consumer.calls, [])
        self.consumer.used.clear()
        self.channels.refresh()
        self.assertEqual(self.channels.catalog.setter_channels["b"], ("A",))

    def test_a_failing_window_restores_everything(self):
        before, devices = self.channels.catalog, self.channels.devices
        del self.host.devices["b"]
        self.consumer.fail = "install"
        with self.assertRaisesRegex(RuntimeError, "install failed"):
            self.channels.refresh()
        self.assertIs(self.channels.catalog, before)
        self.assertIs(self.channels.devices, devices)
        self.assertIs(self.consumer.restored, before)
        self.assertFalse(self.channels.replacing)
        self.assertEqual(self.events, [])
        self.assertTrue(self.channels.service.write("b_A", 1.0).written)

        self.consumer.restore_failures = [("restore device buttons", ValueError("gone"))]
        with self.assertRaises(DeviceCatalogRollbackError) as caught:
            self.channels.refresh()
        self.assertEqual(caught.exception.failures[0][0], "restore device buttons")

        self.consumer.fail = "prepare"
        with self.assertRaisesRegex(RuntimeError, "prepare failed"):
            self.channels.refresh()
        self.assertIs(self.channels.catalog, before)

    def test_a_replacement_inside_a_replacement_is_refused(self):
        raised = []

        def install(_plan, _staged):
            try:
                self.channels.refresh()
            except DeviceCatalogBusyError as error:
                raised.append(error)

        self.consumer.install = install
        self.channels.refresh()
        self.assertEqual(len(raised), 1)

    def test_a_failing_clean_up_keeps_the_new_catalog(self):
        lines = []
        self.channels.log = lambda level, message: lines.append((level, message))
        self.host.devices["c"] = FakeDevice()
        self.consumer.fail = "finish"
        staged = self.channels.refresh()
        self.assertIs(self.channels.catalog, staged)
        self.assertIn("c", staged.equipment)
        self.assertEqual(len(self.events), 1)
        self.assertEqual([level for level, _message in lines], ["ERROR"])
        self.assertIn("finish failed", lines[0][1])


class VirtualChannelTests(SessionChannelsTestCase):
    def test_artificial_writes_reach_the_devices_with_the_scan_range(self):
        self.map_artificial()
        self.channels.set_scan_range_limits({("a", "A"): (-1.0, 1.0)})
        self.assertTrue(self.channels.service.write("artificial_channel_n", 0.5).written)
        self.assertIn("A", self.host.devices["a"].values)
        self.assertIn("A", self.host.devices["b"].values)
        self.assertTrue(self.channels.service.write("artificial_channel_n", 9.0).refused)

    def test_renaming_the_artificial_channels(self):
        before = self.channels.catalog
        self.consumer.used["artificial_channel_n"] = "Scan list 'probe': level0"
        pair = self.channels.artificial.entries[0].channel

        def rename():
            pair.rename_channels(("density", "E"))

        with self.assertRaises(DeviceCatalogReferenceError):
            self.channels.change_artificial(rename)
        self.assertIs(self.channels.catalog, before)
        self.assertEqual(pair.artificial_channels, ("n", "E"))
        self.consumer.used.clear()
        self.channels.change_artificial(rename)
        self.assertEqual(self.channels.catalog.setter_channels["artificial_channel"], ("density", "E"))

    def compensation(self):
        logic = self.channels.compensation
        mapping = logic.add_mapping()
        logic.set_points(mapping.mapping_id, [0.0, 1.0, 2.0], [0.0, 1.0, 2.0])
        logic.update_mapping(
            mapping.mapping_id, source_set="a_A", source_read="a_A", target_set="b_A", target_read="b_A"
        )
        logic.fit(mapping.mapping_id, model="polynomial", options={"degree": 1})
        return logic, mapping.mapping_id

    def test_an_active_mapping_publishes_its_channels(self):
        logic, mapping_id = self.compensation()
        self.channels.change_compensation(lambda: logic.activate(mapping_id))
        self.assertEqual(self.channels.catalog.setter_channels["compensated_source"], ("a_A",))
        self.assertEqual(self.channels.catalog.setter_channels["compensated_target"], ("b_A",))
        self.assertTrue(self.channels.service.write("compensated_source_a_A", 1.0).written)
        self.assertEqual(self.host.devices["a"].values, {"A": 1.0})

    def test_a_refused_change_puts_the_mapping_back(self):
        logic, mapping_id = self.compensation()
        self.consumer.fail = "install"
        with self.assertRaises(RuntimeError):
            self.channels.change_compensation(lambda: logic.activate(mapping_id))
        self.assertFalse(logic.get(mapping_id).active)
        self.assertNotIn("compensated_source", self.channels.catalog.setter_channels)

    def test_a_mapping_whose_channel_is_gone_is_switched_off(self):
        logic, mapping_id = self.compensation()
        self.channels.change_compensation(lambda: logic.activate(mapping_id))
        self.host.setter_filters["b"] = ("B",)
        self.channels.refresh()
        self.assertFalse(logic.get(mapping_id).active)
        self.assertNotIn("compensated_target", self.channels.catalog.setter_channels)
        # Its compensated channels are unknown now, not a call without end.
        with self.assertRaises(KeyError):
            self.channels.service.write("compensated_target_b_A", 1.0)

    def test_a_failing_window_leaves_the_mapping_active(self):
        logic, mapping_id = self.compensation()
        self.channels.change_compensation(lambda: logic.activate(mapping_id))
        self.host.setter_filters["b"] = ("B",)
        self.consumer.fail = "install"
        with self.assertRaisesRegex(RuntimeError, "install failed"):
            self.channels.refresh()
        self.assertTrue(logic.get(mapping_id).active)
        self.assertIn("compensated_target", self.channels.catalog.setter_channels)
        self.assertTrue(self.channels.service.write("compensated_target_b_A", 1.0).written)
        self.assertEqual(self.host.devices["b"].values, {"A": 1.0})


class SessionAfterEnterTests(unittest.TestCase):
    """Add and the scan settings after Enter ZMeter."""

    def setUp(self):
        self.host = FakeHost()
        self.events: list = []
        bus = EventBus()
        bus.subscribe(self.events.append)
        self.session = Session(self.host, bus=bus, drivers=[d.driver_id for d in DRIVERS])
        self.session.replace(config(entry("a"), entry("b")))
        with self.assertRaises(SessionError):
            self.session.channels
        self.session.freeze()
        self.channels = self.session.channels
        self.addCleanup(self.channels.close)
        self.consumer = self.channels.consumer = FakeConsumer()
        self.host.calls.clear()

    def test_the_declared_range_is_the_scan_range(self):
        self.assertEqual(self.channels.catalog.active_scan_range_limits[("a", "A")], (-10.0, 10.0))
        self.assertEqual((self.session.scan_limits.configured, self.session.scan_limits.active), (4, 4))

    def test_a_device_can_be_added_and_used(self):
        device = self.session.add("sr860", address="GPIB0::4::INSTR")
        self.assertEqual(self.session.names, ("a", "b", "sr860_0"))
        self.assertEqual(self.channels.catalog.setter_channels["sr860_0"], ("A", "B"))
        self.assertIn(("sr860_0", "A"), self.channels.catalog.active_scan_range_limits)
        self.assertTrue(self.channels.service.write("sr860_0_A", 1.0).written)
        self.assertTrue(self.channels.service.write("sr860_0_A", 11.0).refused)
        self.assertTrue(self.session.dirty)
        self.assertIn(DeviceListChanged(("a", "b", "sr860_0")), self.events)
        self.session.connect(device.name)
        self.host.last_report(device.name)(DeviceStatus.CONNECTED)
        self.assertEqual(self.session.connected_names(), ("sr860_0",))

    def test_a_new_channel_is_never_without_its_range(self):
        seen = []

        def install(_plan, staged):
            seen.append(staged.active_scan_range_limits.get(("sr860_0", "A")))

        self.consumer.install = install
        self.session.add("sr860")
        self.assertEqual(seen, [(-10.0, 10.0)])

    def test_a_device_that_cannot_be_built_or_published_is_not_kept(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.session.save(Path(folder.name) / "c.json")
        before = self.channels.catalog
        self.host.fail_build["sr860_0"] = "no such port"
        with self.assertRaisesRegex(SessionError, "no such port"):
            self.session.add("sr860")
        self.assertEqual(self.session.names, ("a", "b"))
        self.host.fail_build.clear()
        self.consumer.fail = "install"
        with self.assertRaisesRegex(SessionError, "install failed"):
            self.session.add("sr860")
        self.assertEqual(self.session.names, ("a", "b"))
        self.assertEqual(self.host.calls[-1], ("terminate", "sr860_0"))
        self.assertNotIn("sr860_0", self.channels.catalog.equipment)
        self.assertEqual(self.channels.catalog.setter_channels, before.setter_channels)
        self.assertNotIn(("sr860_0", "A"), self.channels.scan_range_limits)
        self.assertFalse(self.session.dirty)

    def test_nothing_changes_while_a_scan_runs(self):
        self.consumer.busy = ("scan running",)
        self.assertEqual(self.session.busy(), ("scan running",))
        with self.assertRaisesRegex(SessionError, r"cannot add a device while ZMeter is busy \(scan running\)"):
            self.session.add("sr860")
        self.assertEqual(self.host.calls, [])
        self.consumer.closing = ("ZMeter is closing",)
        with self.assertRaisesRegex(SessionError, "not possible now: ZMeter is closing"):
            self.session.set_scan_settings("a", scan_ranges={"A": ScanRange(0.0, 1.0)}, scan_channels=None)
        self.assertEqual(self.host.calls, [])

    def test_the_running_scan_keeps_the_settings_it_uses(self):
        self.consumer.busy = ("scan running",)
        self.consumer.works = (
            RunningWork("the running scan 'map'", written=frozenset({"a_A"}), read=frozenset({"a_X"})),
        )
        self.assertEqual(
            self.session.in_use("a"), ({"A": "the running scan 'map'"}, {"X": "the running scan 'map'"})
        )
        with self.assertRaisesRegex(SessionError, "the running scan 'map' writes a_A"):
            self.session.set_scan_settings("a", scan_ranges={"A": ScanRange(0.0, 1.0)}, scan_channels=None)
        with self.assertRaisesRegex(SessionError, "the running scan 'map': a_X"):
            self.session.set_scan_settings(
                "a", scan_ranges={}, scan_channels=ScanChannels(readout=())
            )
        # The other channel is free: its range and its tick.
        self.session.set_scan_settings("a", scan_ranges={"B": ScanRange(0.0, 1.0)}, scan_channels=None)
        self.assertEqual(self.channels.catalog.active_scan_range_limits[("a", "B")], (0.0, 1.0))
        self.session.set_scan_settings("a", scan_ranges={}, scan_channels=ScanChannels(control=("A",)))
        self.assertEqual(self.channels.catalog.setter_channels["a"], ("A",))

    def test_ticks_and_ranges_change(self):
        ticks = ScanChannels(control=("A",))
        self.session.set_scan_settings("a", scan_ranges={"A": ScanRange(None, 2.0)}, scan_channels=ticks)
        catalog = self.channels.catalog
        self.assertEqual(catalog.setter_channels["a"], ("A",))
        self.assertEqual(catalog.active_scan_range_limits[("a", "A")], (-10.0, 2.0))
        self.assertNotIn(("a", "B"), catalog.active_scan_range_limits)
        self.assertIn(ScanSettingsChanged("a"), self.events)
        # A range alone does not replace the windows' channel lists.
        self.consumer.calls.clear()
        self.session.set_scan_settings("a", scan_ranges={}, scan_channels=ticks)
        self.assertEqual(self.consumer.calls, [])
        self.assertEqual(self.channels.catalog.active_scan_range_limits[("a", "A")], (-10.0, 10.0))

    def test_a_tick_in_use_stays(self):
        self.consumer.used["a_B"] = "an output of 'Linear'"
        previous = self.session.device("a").entry
        with self.assertRaisesRegex(SessionError, "still used by an output of 'Linear'"):
            self.session.set_scan_settings(
                "a", scan_ranges={"A": ScanRange(0.0, 1.0)}, scan_channels=ScanChannels(control=("A",))
            )
        self.assertEqual(self.session.device("a").entry, previous)
        self.assertEqual(self.channels.catalog.setter_channels["a"], ("A", "B"))
        self.assertEqual(self.channels.catalog.active_scan_range_limits[("a", "A")], (-10.0, 10.0))
        # The host got the previous ticks back.
        self.assertEqual(self.host.calls[-1], ("update_scan_channels", "a", None))


if __name__ == "__main__":
    unittest.main()
