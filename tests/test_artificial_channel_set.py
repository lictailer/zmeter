"""Several artificial channels (phase 2 U4): the list of the session, two
entries in one scan, the scan file record, and the window. No hardware."""

import json
import os
import tempfile
import unittest
from unittest import mock

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import numpy as np
from PyQt6 import QtWidgets

from core.artificial_channels_window import ArtificialChannelsWindow
from core.scan_logic import ScanLogic
from tests.fake_channel_host import FakeChannelHost, FakeDevice
from zcore.channels.artificial_set import ArtificialNameError
from zcore.channels.catalog import DeviceCatalogBusyError
from zcore.channels.session_channels import SessionChannels
from zcore.channels.skip_count import count_skipped_points

N, E = "artificial_channel_n", "artificial_channel_E"
N2, E2 = "artificial_channel_n2", "artificial_channel_E2"

OLD_PRESET = {
    "original_channels": {"x": "a_A", "y": "b_A"},
    "artificial_channels": {"x": "density", "y": "field"},
    "coordinate_pairs": [[[0, 0], [0, 0]], [[1, 0], [1, 1]], [[0, 1], [1, -1]]],
    "original_channel_limits": {"x": [-2.0, 2.0], "y": [-2.0, 2.0]},
}


def level(setters, rows, getters=()):
    return {
        "setters": {
            f"setter{index}": {"channel": channel, "explicit": False, "linear_setting": {}, "explicit_setting": []}
            for index, channel in enumerate(setters)
        },
        "setting_array": np.array(rows, dtype=float),
        "setting_method": "[" + ",".join(str(i) for i in range(len(setters))) + "]",
        "getters": list(getters),
        "setting_time": 0.0,
        "initial_wait_time": 0.0,
        "manual_set_before": [],
        "manual_set_after": [],
    }


class SetCase(unittest.TestCase):
    def setUp(self):
        self.host = FakeChannelHost({name: FakeDevice() for name in ("a", "b", "c", "d")})
        self.channels = SessionChannels(self.host)
        self.addCleanup(self.channels.close)
        self.set = self.channels.artificial
        self.first = self.set.entries[0]
        self.configure(self.first, "a_A", "b_A", ("n", "E"))

    def configure(self, entry, x, y, names, limits=(-10.0, 10.0)):
        channel = entry.channel
        channel.RAMP_INTER_STEP_DELAY_S = 0.0
        self.channels.change_artificial(
            lambda: channel.apply_configuration(
                x, y, *names, channel.default_coordinate_pairs, limits, limits, emit_signals=False
            )
        )

    def second(self, x="c_A", y="d_A", **options):
        entry = self.channels.change_artificial(lambda: self.set.create("linear"))
        self.configure(entry, x, y, ("n2", "E2"), **options)
        return entry

    def published(self):
        return self.channels.catalog.setter_channels.get("artificial_channel", ())


class ListTests(SetCase):
    def test_a_new_entry_gets_names_that_are_free(self):
        self.assertEqual((self.first.name, self.first.type), ("Linear", "linear"))
        entry = self.channels.change_artificial(lambda: self.set.create("linear"))
        self.assertEqual(entry.name, "Linear 2")
        self.assertEqual(entry.channel.artificial_channels, ("n2", "E2"))
        self.assertEqual(self.published(), ("n", "E", "n2", "E2"))
        self.assertEqual(self.channels.catalog.getter_channels["artificial_channel"], ("n", "E", "n2", "E2"))

    def test_a_copy_has_the_settings_and_its_own_names(self):
        self.configure(self.first, "a_A", "b_A", ("n", "E"), limits=(-3.0, 3.0))
        copy = self.channels.change_artificial(lambda: self.set.copy(self.first.entry_id))
        self.assertEqual(copy.name, "Linear copy")
        ours, theirs = self.first.channel.to_config(), copy.channel.to_config()
        self.assertEqual(theirs["artificial_channels"], {"x": "n2", "y": "E2"})
        for key in ("original_channels", "coordinate_pairs", "original_channel_limits", "readbacks"):
            self.assertEqual(ours[key], theirs[key])

    def test_channel_names_are_unique(self):
        second = self.second()
        with self.assertRaisesRegex(ArtificialNameError, "'n' of 'Linear 2' is already used by 'Linear'"):
            self.configure(second, "c_A", "d_A", ("n", "other"))
        self.assertEqual(second.channel.artificial_channels, ("n2", "E2"))
        self.assertEqual(self.published(), ("n", "E", "n2", "E2"))
        with self.assertRaisesRegex(ArtificialNameError, "must be different"):
            self.configure(second, "c_A", "d_A", ("k", "k"))

    def test_entry_names_are_unique(self):
        second = self.second()
        for name in ("Linear", "  "):
            with self.assertRaises(ArtificialNameError):
                self.set.rename(second.entry_id, name)
        self.set.rename(second.entry_id, " Top cell ")
        self.assertEqual(second.name, "Top cell")

    def test_a_deleted_entry_leaves_the_channel_list(self):
        second = self.second()
        self.channels.change_artificial(lambda: self.set.remove(second.entry_id))
        self.assertEqual(self.published(), ("n", "E"))
        with self.assertRaises(KeyError):
            self.channels.service.write(N2, 0.1)
        self.channels.change_artificial(lambda: self.set.remove(self.first.entry_id))
        self.assertNotIn("artificial_channel", self.channels.catalog.setter_channels)

    def test_a_refused_change_restores_the_list(self):
        self.host.busy = ("scan running",)
        with self.assertRaises(DeviceCatalogBusyError):
            self.channels.change_artificial(lambda: self.set.create("linear"))
        self.host.busy = ()

        def broken():
            self.set.create("linear")
            self.first.channel.rename_channels(("k", "l"))
            raise RuntimeError("no")

        with self.assertRaises(RuntimeError):
            self.channels.change_artificial(broken)
        self.assertEqual(self.set.entries, (self.first,))
        self.assertEqual(self.first.channel.artificial_channels, ("n", "E"))

    def test_an_old_preset_loads_as_one_linear_entry(self):
        channel = self.first.channel
        self.channels.change_artificial(lambda: channel.apply_config(OLD_PRESET))
        self.assertEqual(self.published(), ("density", "field"))
        self.assertEqual(channel.type, "linear")
        self.assertEqual(channel.readback_of("a_A"), "a_A")  # the default one
        saved = channel.to_config()
        self.assertEqual(saved["type"], "linear")
        channel.apply_config(json.loads(json.dumps(saved)))
        self.assertEqual(channel.to_config(), saved)


class ScanTests(SetCase):
    def scan(self, levels):
        logic = ScanLogic(channels=self.channels.service)
        errors = []
        logic.sig_scan_error.connect(errors.append)
        logic.initialize_scan_data({"levels": levels})
        logic.reset_flags()
        logic.go_scan = True
        logic.run()
        self.assertEqual(errors, [])
        return logic

    def test_two_entries_in_one_scan(self):
        self.second()
        logic = self.scan(
            {
                "level0": level([N], [[0.0, 1.0]], ["a_A", "c_A"]),
                "level1": level([N2], [[2.0, 4.0]]),
            }
        )
        data = logic.level_data_arrays[0]
        self.assertEqual(data[0].tolist(), [[0.0, 0.5], [0.0, 0.5]])
        self.assertEqual(data[1].tolist(), [[1.0, 1.0], [2.0, 2.0]])

    def test_a_refused_outer_target_is_not_completed_by_the_other_entry(self):
        """n2 = 9 lies outside the limits of its entry. The level below sweeps
        n and E of the first entry: they do not bring n2 back."""
        self.second(limits=(-2.0, 2.0))
        logic = self.scan(
            {
                "level0": level([N], [[0.0, 1.0]], ["a_A"]),
                "level1": level([E, N2], [[0.0, 0.0], [9.0, 1.0]]),
            }
        )
        data = logic.level_data_arrays[0][0]
        self.assertTrue(all(value != value for value in data[0]))
        self.assertEqual(data[1].tolist(), [0.0, 0.5])

    def test_each_entry_is_counted_with_its_own_limits(self):
        self.second(limits=(-2.0, 2.0))
        found = count_skipped_points(
            self.channels.service, [((N, N2), [[1.0, 2.0, 3.0], [1.0, 5.0, 9.0]])]
        )
        self.assertEqual([(count.channel, count.skipped) for count in found], [(N2, 2)])

    def test_the_record_holds_the_formula_of_the_entries_in_use(self):
        self.second()
        record, shared = self.channels.artificial_in_scan([N2, "a_A"], [N2, "a_A"])
        self.assertEqual([entry["name"] for entry in record], ["Linear 2"])
        self.assertEqual(record[0]["type"], "linear")
        self.assertEqual(record[0]["original_channels"], {"x": "c_A", "y": "d_A"})
        self.assertIn("n2=1*c_A", record[0]["equations"]["forward_x"])
        self.assertEqual(len(record[0]["coordinate_pairs"]), 3)
        self.assertEqual(shared, [])
        json.dumps(record)

    def test_a_shared_output_is_named(self):
        self.second(x="a_A")
        _record, shared = self.channels.artificial_in_scan([N, N2], [N, N2])
        self.assertEqual(shared, ["a_A is moved by Linear and Linear 2"])
        self.assertEqual(self.channels.artificial_in_scan([N, "c_A"], [N, "c_A"])[1], [])
        # A channel that is only read moves nothing.
        record, shared = self.channels.artificial_in_scan([N, N2], [N2])
        self.assertEqual((len(record), shared), (2, []))


class WindowTests(SetCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])

    def setUp(self):
        super().setUp()
        self.window = ArtificialChannelsWindow(self.channels)
        self.addCleanup(self.window.deleteLater)

    def names(self):
        entries = self.window.entry_list
        return [entries.item(row).text() for row in range(entries.count())]

    def test_new_copy_and_delete(self):
        self.window.new_button.click()
        self.assertEqual(self.names(), ["Linear", "Linear 2"])
        self.assertEqual(self.window.current_page.logic.artificial_channels, ("n2", "E2"))
        self.window.select(self.first.entry_id)
        self.assertEqual(self.window.current_page.logic.artificial_channels, ("n", "E"))
        self.window.copy_button.click()
        self.assertEqual(self.names(), ["Linear", "Linear 2", "Linear copy"])
        answers = QtWidgets.QMessageBox.StandardButton
        with mock.patch.object(QtWidgets.QMessageBox, "question", return_value=answers.No):
            self.window.delete_button.click()
        self.assertEqual(len(self.names()), 3)
        with mock.patch.object(QtWidgets.QMessageBox, "question", return_value=answers.Yes):
            for _ in range(3):
                self.window.delete_button.click()
        self.assertEqual(self.names(), [])
        self.assertIsNone(self.window.current_page)
        self.assertFalse(self.window.delete_button.isEnabled())
        self.window.new_button.click()
        self.assertEqual(self.names(), ["Linear"])

    def test_rename_in_the_list(self):
        self.window.new_button.click()
        item = self.window.entry_list.currentItem()
        item.setText("Top cell")
        self.app.processEvents()
        self.assertEqual(self.names(), ["Linear", "Top cell"])
        with mock.patch.object(QtWidgets.QMessageBox, "warning") as warning:
            self.window.entry_list.currentItem().setText("Linear")
            self.app.processEvents()
        warning.assert_called_once()
        self.assertEqual(self.names(), ["Linear", "Top cell"])

    def test_a_refused_new_shows_the_reason(self):
        self.host.busy = ("scan running",)
        with mock.patch.object(QtWidgets.QMessageBox, "warning") as warning:
            self.window.new_button.click()
        self.assertIn("scan running", warning.call_args.args[2])
        self.assertEqual(self.names(), ["Linear"])

    def test_save_and_load_a_page(self):
        with tempfile.TemporaryDirectory() as folder:
            path = os.path.join(folder, "old.json")
            with open(path, "w", encoding="utf-8") as handle:
                json.dump(OLD_PRESET, handle)
            dialog = QtWidgets.QFileDialog
            with mock.patch.object(dialog, "getOpenFileName", return_value=(path, "")):
                self.window.current_page._on_load_config_clicked()
            self.assertEqual(self.published(), ("density", "field"))
            self.assertEqual(self.names(), ["Linear"])
            self.assertIn("density", self.window.entry_list.item(0).toolTip())
            saved = os.path.join(folder, "new.json")
            with mock.patch.object(dialog, "getSaveFileName", return_value=(saved, "")):
                self.window.current_page._on_save_config_clicked()
            with open(saved, encoding="utf-8") as handle:
                self.assertEqual(json.load(handle), self.first.channel.to_config())

    def test_the_output_menus_follow_the_channel_list(self):
        self.window.new_button.click()
        self.window.refresh_channels({"z": ["V"]}, {"z": ["V"]}, frozenset())
        for page in self.window.pages.values():
            self.assertEqual(page.ocx_nested_menu.choice_names, {"z_V"})


if __name__ == "__main__":
    unittest.main()
