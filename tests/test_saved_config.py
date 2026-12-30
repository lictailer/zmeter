"""The config folder of a ZMeter folder: Save All Config, and what the next
start loads (experience update part 3, item 4.1). No hardware."""

import json
import os
import shutil
import tempfile
import unittest
from pathlib import Path
from unittest import mock

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PyQt6 import QtWidgets

from core.shared_runtime import RuntimeServices
from tests.device_config_fixture import (
    create_device_manager_start,
    create_main_window,
    write_test_json_config,
)
from tests.fake_channel_host import FakeChannelHost, FakeDevice
from tests.test_shift_compensation_logic import g_x
from zcore.channels.saved_config import ARTIFICIAL_FILE, COMPENSATION_FILE, load_channels, save_channels
from zcore.channels.session_channels import SessionChannels
from zcore.channels.shift_compensation.persistence import load_set
from zcore.saved_settings import SETTINGS_FILE, SavedSettings


class FolderCase(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.folder = Path(folder.name) / "config"


class SavedSettingsTests(FolderCase):
    def settings(self):
        settings = SavedSettings(self.folder)
        self.problems = []
        settings.report = self.problems.append
        return settings

    def test_a_fresh_folder_has_the_defaults_and_no_file(self):
        group = self.settings().group("devices", "k")
        self.assertEqual(group.get("limit", 1.0), 1.0)
        group.set("limit", 1.0, 1.0)
        self.assertFalse(self.folder.exists())

    def test_a_change_is_saved_at_once_and_a_default_is_left_out(self):
        settings = self.settings()
        group = settings.group("devices", "k")
        group.set("limit", 2.0, 1.0)
        settings.group("main_window").set("data_path", "D:\\data")
        again = self.settings()
        self.assertEqual(again.group("devices", "k").get("limit"), 2.0)
        self.assertEqual(again.group("main_window").get("data_path"), "D:\\data")
        again.group("devices", "k").set("limit", 1.0, 1.0)
        saved = json.loads((self.folder / SETTINGS_FILE).read_text(encoding="utf-8"))
        self.assertEqual(saved["devices"], {"k": {}})
        self.assertEqual((saved["format"], saved["version"]), ("zmeter.settings", 1))

    def test_a_file_that_cannot_be_read_is_kept(self):
        self.folder.mkdir()
        path = self.folder / SETTINGS_FILE
        path.write_text("{broken", encoding="utf-8")
        settings = self.settings()
        self.assertIn("was not loaded, the defaults are used", settings.problem)
        settings.group("main_window").set("slack_email", "a")
        self.assertEqual((self.folder / "settings.json.unreadable").read_text(encoding="utf-8"), "{broken")
        self.assertEqual(self.settings().group("main_window").get("slack_email"), "a")

    def test_a_failed_save_is_reported_and_the_value_stays_in_use(self):
        settings = self.settings()
        group = settings.group("main_window")
        with mock.patch("zcore.atomic_file.os.replace", side_effect=OSError("disk full")):
            group.set("ppt_path", "x")
        self.assertIn("disk full", self.problems[0])
        self.assertEqual(group.get("ppt_path"), "x")
        self.assertEqual(list(self.folder.iterdir()), [])


class ChannelsTests(FolderCase):
    def session(self, devices="abcd"):
        channels = SessionChannels(FakeChannelHost({name: FakeDevice() for name in devices}))
        self.addCleanup(channels.close)
        return channels

    def prepared(self):
        """A mapping c -> d and two artificial channels, one of them polar
        and over the compensated target."""
        channels = self.session()
        logic = channels.compensation
        mapping = logic.add_mapping()
        x = [float(value) for value in range(0, 180, 10)]
        logic.set_points(mapping.mapping_id, x, [float(g_x(value)) for value in x])
        logic.update_mapping(
            mapping.mapping_id, source_set="c_A", source_read="c_A", target_set="d_A", target_read="d_A"
        )
        logic.fit(mapping.mapping_id, model="polynomial", options={"order": 2})
        channels.change_compensation(lambda: logic.activate(mapping.mapping_id))
        first = channels.artificial.entries[0]
        polar = channels.change_artificial(lambda: channels.artificial.create("polar"))
        for entry, outputs in ((first, ("a_A", "b_A")), (polar, ("a_B", "compensated_target_d_A"))):
            config = {
                **entry.channel.to_config(),
                "original_channels": dict(zip("xy", outputs)),
                "readbacks": {},
            }
            channels.change_artificial(lambda: entry.channel.apply_config(config), entry.entry_id)
        channels.rename_artificial(polar.entry_id, "Top")
        return channels

    def test_the_next_session_has_the_same_channels(self):
        before = self.prepared()
        save_channels(before, self.folder)
        after = self.session()
        written = []
        for device in after.host.devices.values():
            device.values = mock.MagicMock(__setitem__=lambda _self, *item: written.append(item))
        loaded, problems = load_channels(after, self.folder)
        self.assertEqual(problems, [])
        self.assertRegex(loaded[0], r"^1 Shift Compensation mapping, 1 active \(saved \d{4}-\d\d-\d\d\)$")
        self.assertRegex(loaded[1], r"^2 artificial channels \(saved ")
        self.assertEqual(after.artificial.to_config(), before.artificial.to_config())
        self.assertEqual([entry.name for entry in after.artificial.entries], ["Linear", "Top"])
        self.assertEqual(after.catalog.setter_channels, before.catalog.setter_channels)
        self.assertEqual(written, [])  # nothing moves at the start
        # The files are those of the windows.
        self.assertEqual(len(load_set(self.folder / COMPENSATION_FILE)), 1)
        item = json.loads((self.folder / ARTIFICIAL_FILE).read_text(encoding="utf-8"))["artificial_channels"][1]
        after.artificial.entries[1].channel.apply_config(item)

    def test_missing_channels_are_named_and_nothing_is_lost(self):
        save_channels(self.prepared(), self.folder)
        after = self.session("ab")  # c and d are not there today
        loaded, problems = load_channels(after, self.folder)
        self.assertEqual(len(loaded), 2)
        self.assertIn("0 active", loaded[0])
        self.assertEqual(len(problems), 2)
        self.assertIn("loaded inactive", problems[0])
        self.assertRegex(problems[1], "'Top' cannot be used: compensated_target_d_A is not available")
        save_channels(after, self.folder)
        again = self.session("abcd")
        load_channels(again, self.folder)
        self.assertEqual([entry.name for entry in again.artificial.entries], ["Linear", "Top"])
        self.assertEqual(len(again.compensation.mappings()), 1)

    def test_an_untouched_artificial_channel_is_no_problem(self):
        save_channels(self.session(), self.folder)
        self.assertEqual(load_channels(self.session(), self.folder)[1], [])

    def test_an_empty_list_stays_empty(self):
        before = self.session()
        entry = before.artificial.entries[0]
        before.change_artificial(lambda: before.artificial.remove(entry.entry_id), entry.entry_id)
        save_channels(before, self.folder)
        after = self.session()
        load_channels(after, self.folder)
        self.assertEqual(after.artificial.entries, ())

    def test_a_broken_file_leaves_the_other_part_and_the_defaults(self):
        save_channels(self.prepared(), self.folder)
        path = self.folder / ARTIFICIAL_FILE
        payload = json.loads(path.read_text(encoding="utf-8"))
        payload["artificial_channels"][1]["artificial_channels"] = {}
        payload["artificial_channels"][1]["channels"] = {"along": "n"}  # taken by the first one
        path.write_text(json.dumps(payload), encoding="utf-8")
        after = self.session()
        loaded, problems = load_channels(after, self.folder)
        self.assertEqual(len(loaded), 1)
        self.assertIn(f"{path} was not loaded: The channel name 'n'", problems[0])
        self.assertEqual([entry.name for entry in after.artificial.entries], ["Linear"])
        path.write_text("{", encoding="utf-8")
        self.assertIn("was not loaded", load_channels(self.session(), self.folder)[1][0])

    def test_a_fresh_folder_loads_nothing(self):
        self.assertEqual(load_channels(self.session(), self.folder), ([], []))


class MainWindowTests(FolderCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])

    def open(self, folder=None):
        folder = folder or self.folder
        services = RuntimeServices()
        path = folder / "device_config.json"
        if not path.exists():
            path.parent.mkdir(parents=True, exist_ok=True)
            write_test_json_config(path)
        start = create_device_manager_start(services, path)
        window = create_main_window(start, folder.parent, saved_settings=SavedSettings(folder))

        def close():
            window.shutdown_session()
            window.hide()
            window.deleteLater()
            self.app.processEvents()
            services.shutdown()

        self.app.processEvents()
        return window, close

    def test_the_next_start_loads_what_was_saved(self):
        window, close = self.open()
        try:
            self.assertNotIn("Loaded from config", window.system_log.toPlainText())
            list_window = window.artificial_channels_window
            list_window.create("polar")
            window.save_info_path.setPlainText("D:\\runs")
            window.slack_panel.email_edit.setText("me@example.org")
            window.save_config_button.click()
            self.app.processEvents()
            self.assertIn("2 artificial channels, 0 Shift Compensation mappings, scan ranges",
                          window.system_log.toPlainText())
        finally:
            close()
        # The folder copied into another ZMeter folder brings everything, but
        # not the default paths of the old one.
        other = self.folder.parent / "new" / "config"
        shutil.copytree(self.folder, other)
        window, close = self.open(other)
        try:
            log = window.system_log.toPlainText()
            self.assertEqual(log.count("Loaded from config: 2 artificial channels (saved"), 1)
            self.assertEqual(window.artificial_channels_window.entry_list.count(), 2)
            self.assertIn("along", window.setter_equipment_info["artificial_channel"])
            self.assertEqual(window.save_info_path.toPlainText(), "D:\\runs")
            self.assertEqual(window.slack_panel.email_edit.text(), "me@example.org")
            self.assertFalse(window.slack_panel.active_checkbox.isChecked())
            self.assertEqual(window.ppt_path.toPlainText(), str(other.parent / "log.pptx"))
        finally:
            close()

    def test_a_failed_save_is_one_line(self):
        window, close = self.open()
        try:
            with mock.patch("zcore.atomic_file.os.replace", side_effect=OSError("disk full")):
                self.assertFalse(window.save_all_config())
            self.app.processEvents()
            self.assertIn("disk full", window.system_log.toPlainText())
        finally:
            close()


if __name__ == "__main__":
    unittest.main()
