"""Only what the running scan uses is locked (experience update part 3, items
3.3 and 3.4). No hardware."""

import copy
import os
import unittest
from types import SimpleNamespace
from unittest import mock

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PyQt6 import QtWidgets

from tests.fake_channel_host import FakeChannelHost, FakeConsumer, FakeDevice
from tests.test_mainwindow_catalog_refresh import _CatalogWindowCase
from tests.test_shift_compensation_logic import g_x
from zcore.channels.catalog import ChannelInUseError, DeviceCatalogReferenceError
from zcore.channels.in_use import RunningWork
from zcore.channels.session_channels import SessionChannels

SCAN = "the running scan 'map'"


class Finder(FakeDevice):
    """A device that moves a_A and reads b_X itself, like autofocus."""

    def __init__(self):
        super().__init__(controls=("focus",), readouts=("done",))

    def find_catalog_references(self, *, removed_setters, removed_getters, removed_device_labels):
        return [*({"a_A"} & set(removed_setters)), *({"b_X"} & set(removed_getters))]


class RunningWorkTests(unittest.TestCase):
    def setUp(self):
        self.host = FakeChannelHost({name: FakeDevice() for name in "abcd"})
        self.host.devices["af"] = Finder()
        self.channels = SessionChannels(self.host)
        self.addCleanup(self.channels.close)
        self.consumer = self.channels.consumer = FakeConsumer()
        self.first = self.channels.artificial.entries[0]
        self.configure(self.first, "a_A", "b_A")

    def configure(self, entry, x, y):
        config = {
            **entry.channel.to_config(),
            "original_channels": {"x": x, "y": y},
            "readbacks": {},
        }
        self.channels.change_artificial(lambda: entry.channel.apply_config(config), entry.entry_id)

    def run_scan(self, written=(), read=()):
        self.consumer.works = (RunningWork(SCAN, frozenset(written), frozenset(read)),)

    def used(self):
        (work,) = self.channels.running()
        return work

    def map_shift(self):
        logic = self.channels.compensation
        mapping = logic.add_mapping()
        x = [float(v) for v in range(0, 180, 10)]
        logic.set_points(mapping.mapping_id, x, [float(g_x(v)) for v in x])
        logic.update_mapping(
            mapping.mapping_id, source_set="c_A", source_read="c_A", target_set="d_A", target_read="d_A"
        )
        logic.fit(mapping.mapping_id, model="polynomial", options={"order": 2})
        self.channels.change_compensation(lambda: logic.activate(mapping.mapping_id))
        return mapping.mapping_id

    def test_an_artificial_channel_reaches_its_outputs(self):
        self.run_scan({"artificial_channel_n"}, {"c_X"})
        self.assertLessEqual({"artificial_channel_n", "a_A", "b_A"}, self.used().written)
        self.assertEqual(self.used().read, {"c_X"})

    def test_a_compensated_target_does_not_reach_the_source(self):
        self.map_shift()
        self.run_scan({"compensated_target_d_A"})
        self.assertIn("d_A", self.used().written)
        self.assertNotIn("compensated_source_c_A", self.used().written)
        self.run_scan({"compensated_source_c_A"})
        self.assertLessEqual({"c_A", "d_A"}, self.used().written)

    def test_a_device_that_moves_channels_itself_reaches_them(self):
        self.run_scan({"af_focus"})
        self.assertIn("a_A", self.used().written)
        self.assertIn("b_X", self.used().read)
        self.assertNotIn("c_A", self.used().written)
        self.assertEqual(self.channels.device_users("a")[0], {"A": SCAN})

    def test_the_artificial_channel_a_scan_uses_is_locked(self):
        for written in ({"artificial_channel_E"}, {"a_A"}, {"af_focus"}):
            with self.subTest(written=written):
                self.run_scan(written)
                self.assertEqual(self.channels.artificial_user(self.first.entry_id), SCAN)
                with self.assertRaisesRegex(ChannelInUseError, "The running scan 'map' uses 'Linear'"):
                    self.configure(self.first, "c_A", "d_A")
                with self.assertRaises(ChannelInUseError):
                    self.channels.change_artificial(
                        lambda: self.channels.artificial.remove(self.first.entry_id), self.first.entry_id
                    )
                self.assertEqual(self.first.channel.original_channels, ("a_A", "b_A"))

    def test_another_artificial_channel_stays_free_during_a_scan(self):
        self.run_scan({"a_A"}, {"a_X"})
        second = self.channels.change_artificial(lambda: self.channels.artificial.create("linear"))
        self.configure(second, "c_A", "d_A")
        self.assertEqual(second.channel.original_channels, ("c_A", "d_A"))
        # Not onto a gate that the scan moves.
        with self.assertRaises(ChannelInUseError):
            self.configure(second, "a_A", "d_A")
        self.assertEqual(second.channel.original_channels, ("c_A", "d_A"))
        self.channels.change_artificial(
            lambda: self.channels.artificial.remove(second.entry_id), second.entry_id
        )

    def test_a_refused_change_does_not_touch_a_channel_in_use(self):
        """Putting the list back must not reset the ramp start of an entry
        that the scan moves meanwhile."""
        second = self.channels.change_artificial(lambda: self.channels.artificial.create("linear"))
        self.run_scan({"a_A"})
        with (
            mock.patch.object(self.first.channel, "restore_configuration_state") as restore,
            self.assertRaises(ChannelInUseError),
        ):
            self.configure(second, "a_A", "d_A")
        restore.assert_not_called()

    def test_mappings_of_a_running_scan_are_locked_and_others_free(self):
        used = self.map_shift()
        logic = self.channels.compensation
        self.run_scan({"compensated_source_c_A"})
        with self.assertRaisesRegex(ChannelInUseError, "The running scan 'map' uses the mapping"):
            self.channels.change_compensation(lambda: logic.deactivate(used))
        self.assertTrue(logic.get(used).active)
        self.run_scan({"c_A"}, {"d_A"})  # the plain channels: not corrected
        self.channels.change_compensation(lambda: logic.deactivate(used))
        self.assertFalse(logic.get(used).active)

    def test_a_channel_that_listed_scans_use_can_go_with_one_line(self):
        self.consumer.scans["d_A"] = "scan 'later' in the queue"
        del self.host.devices["d"]
        with mock.patch.object(self.channels, "_log") as log:
            self.channels.refresh()
        text = next(call.args[1] for call in log.call_args_list if call.args[0] == "WARNING")
        self.assertIn("d_A", text)
        self.assertIn("scan 'later' in the queue", text)
        self.assertNotIn("d", self.channels.catalog.setter_channels)

    def test_a_line_names_the_queued_scans_that_get_the_new_settings(self):
        mapping = self.map_shift()
        logic = self.channels.compensation
        self.consumer.scans = {
            "compensated_target_d_A": "scan 'later' in the queue",
            "artificial_channel_n": "scan 'last' in the queue",
        }
        with mock.patch.object(self.channels, "_log") as log:
            self.channels.change_compensation(lambda: logic.update_mapping(mapping, name="top"))
            log.assert_not_called()  # the name changes no value
            self.channels.change_compensation(
                lambda: logic.fit(mapping, model="polynomial", options={"order": 1})
            )
            self.assertIn("scan 'later' in the queue", log.call_args.args[1])
            self.configure(self.first, "b_A", "a_A")
            self.assertIn("scan 'last' in the queue", log.call_args.args[1])

    def test_a_channel_that_the_running_scan_uses_stays(self):
        self.run_scan({"d_A"}, {"d_X"})
        self.host.setter_filters["d"] = ("B",)
        with self.assertRaisesRegex(DeviceCatalogReferenceError, "the running scan 'map': d_A"):
            self.channels.refresh()
        self.assertIn("A", self.channels.catalog.setter_channels["d"])


class ScanListTests(_CatalogWindowCase):
    def setUp(self):
        super().setUp()
        self.item = self.window.scanlist.list_available.get_widgets()[0]
        self.scan = self.item.scan

    def choose(self, setter):
        info = copy.deepcopy(self.scan.all_level_setting.all_level_info)
        for level in info.values():
            level["getters"] = ["none"]
            for entry in level["setters"].values():
                entry["channel"] = "none"
        info["level0"]["setters"]["setter0"]["channel"] = setter
        self.scan.all_level_setting.all_level_info = info

    def test_only_a_scan_that_runs_is_running_work(self):
        self.choose(f"{self.label}_channel_A")
        self.assertEqual(self.window.scanlist.running_work(), ())
        with mock.patch.object(self.scan, "_scan_state", "running"):
            (work,) = self.window.scanlist.running_work()
        self.assertIn("the running scan", work.name)
        self.assertEqual(work.written, {f"{self.label}_channel_A"})

    def test_a_manual_set_is_running_work(self):
        scanlist = self.window.scanlist
        item = SimpleNamespace(channel_name=f"{self.label}_channel_A")
        with mock.patch.object(scanlist, "worker_display_name", return_value="set A"):
            scanlist._begin_manual_operation(item)
            (work,) = scanlist.running_work()
            scanlist._end_manual_operation(item)
        self.assertEqual((work.name, set(work.written)), ("the manual set 'set A'", {item.channel_name}))
        self.assertEqual(scanlist.running_work(), ())

    def test_the_menus_of_a_running_scan_follow_when_it_ends(self):
        self.choose(f"{self.label}_channel_A")
        self.scan._set_scan_state("running")
        with mock.patch.object(self.scan.all_level_setting, "refresh_catalog_choices") as refresh:
            self.window.scanlist.refresh_catalog({"new": ["x"]}, {"new": ["y"]})
            refresh.assert_not_called()
            self.scan._set_scan_state("finalizing")
            refresh.assert_not_called()
            self.scan._set_scan_state("idle")
            refresh.assert_called_once()
        self.assertEqual(self.scan.setter_equipment_info, {"new": ["x"]})

    def test_a_scan_with_a_missing_channel_does_not_start(self):
        self.choose("gone_channel")
        with mock.patch.object(self.scan, "_acquire_runtime_activity_reservation") as acquire:
            with self.assertRaisesRegex(RuntimeError, r"not available now: gone_channel \(level0 setter A\)"):
                self.scan._start_scan_now()
        acquire.assert_not_called()
        self.assertEqual(self.scan.scan_state, "idle")

    def test_a_listed_scan_does_not_keep_an_artificial_channel(self):
        self.choose("artificial_channel_n")
        page = self.window.artificial_channels_window.current_page
        page.name_edits[0].setText("density")
        with mock.patch.object(QtWidgets.QMessageBox, "warning") as warning:
            self.assertTrue(page._on_set_config_clicked())
        warning.assert_not_called()
        self.assertIn("density", self.window.channels.catalog.setter_channels["artificial_channel"])
        with self.assertRaisesRegex(RuntimeError, "artificial_channel_n"):
            self.scan._start_scan_now()


if __name__ == "__main__":
    unittest.main()
