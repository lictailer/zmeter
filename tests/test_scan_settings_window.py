"""The scan settings popup, in the Device Manager and in the main window's
Scan Range window (phase 2 PR 7). Offscreen Qt with sim_device (declarative,
declared maximum ranges) and mock_device (old-style). No hardware.
"""

from __future__ import annotations

import json
import os
import tempfile
import unittest
from unittest import mock

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PyQt6 import QtWidgets

from core.mainWindow import MainWindow
from core.scan_info import ScanInfo
from zcore.channels.in_use import RunningWork
from tests.test_device_manager_window import WindowTestCase
from zcore.device_config import DeviceEntry, ScanChannels, ScanRange, load_device_config
from zcore.scan_settings import ControlChannel, DeviceChannels, ReadoutChannel
from zcore.session import DeviceStatus
from zui.device_manager.scan_settings_popup import (
    APPLY,
    CONTROL,
    DISCARD,
    KEEP_EDITING,
    READOUT,
    ScanSettingsDialog,
)

CHANNELS = DeviceChannels(
    controls=(ControlChannel("A", "V", (-10.0, 10.0), ""), ControlChannel("B")),
    readouts=(ReadoutChannel("X", "V"), ReadoutChannel("Y")),
)


class PopupTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])

    def dialog(self, **kwargs):
        options = dict(scan_ranges={}, scan_channels=None)
        options.update(kwargs)
        dialog = ScanSettingsDialog("dev", CHANNELS, **options)
        self.addCleanup(dialog.deleteLater)
        return dialog

    def ok_enabled(self, dialog):
        return dialog.buttons.button(QtWidgets.QDialogButtonBox.StandardButton.Ok).isEnabled()

    def test_shows_ticks_default_range_and_scan_range(self):
        dialog = self.dialog(
            scan_ranges={"A": ScanRange(None, 2.0)}, scan_channels=ScanChannels(control=("A",))
        )
        self.assertEqual(dialog.ticked_names(CONTROL), ("A",))
        self.assertEqual(dialog.ticked_names(READOUT), ("X", "Y"))
        table = dialog.control_table
        self.assertEqual(table.item(0, 3).text(), "-10 to 10")
        self.assertEqual(table.item(1, 3).text(), "not declared")
        low, high = dialog.range_edits("A")
        self.assertEqual((low.text(), high.text()), ("", "2"))
        self.assertEqual(low.placeholderText(), "default")

    def test_editing_ticks_and_ranges(self):
        dialog = self.dialog()
        dialog.set_tick(CONTROL, "B", False)
        dialog.set_tick(READOUT, "Y", False)
        dialog.set_range("A", "-1", "1")
        self.assertEqual(dialog.scan_channels(), ScanChannels(control=("A",), readout=("X",)))
        self.assertEqual(dialog.scan_ranges(), {"A": ScanRange(-1.0, 1.0)})
        dialog.set_all_ticks(CONTROL, True)
        dialog.set_all_ticks(READOUT, True)
        dialog.set_range("A", "", "")
        self.assertIsNone(dialog.scan_channels())
        self.assertEqual(dialog.scan_ranges(), {})

    def test_a_range_outside_the_maximum_range_blocks_ok(self):
        dialog = self.dialog()
        dialog.set_range("A", "-20", "")
        self.assertIn("outside the maximum range", dialog.problem())
        self.assertFalse(self.ok_enabled(dialog))
        dialog.accept()
        self.assertEqual(dialog.result(), 0)
        dialog.set_range("A", "5", "1")
        self.assertIn("above high bound", dialog.problem())
        dialog.set_range("A", "1", "5")
        self.assertEqual(dialog.problem(), "")
        self.assertTrue(self.ok_enabled(dialog))

    def test_ranges_of_channels_the_driver_lacks_are_kept(self):
        dialog = self.dialog(scan_ranges={"gone": ScanRange(0.0, 1.0)})
        self.assertIn("gone", dialog.note_label.text())
        self.assertEqual(dialog.scan_ranges(), {"gone": ScanRange(0.0, 1.0)})

    def test_read_only_while_zmeter_closes(self):
        ticks = ScanChannels(control=("A",))
        dialog = self.dialog(scan_channels=ticks, closed=("ZMeter is closing",))
        with self.assertRaises(RuntimeError):
            dialog.set_tick(CONTROL, "B", True)
        with self.assertRaises(RuntimeError):
            dialog.set_range("A", "0", "1")
        self.assertTrue(dialog.range_edits("A")[0].isReadOnly())
        self.assertEqual(dialog.scan_channels(), ticks)
        self.assertIn("Nothing can be changed now: ZMeter is closing", dialog.note_label.text())

    def test_a_running_scan_locks_only_the_channels_it_uses(self):
        scan = "the running scan 'map'"
        dialog = self.dialog(scan_ranges={"A": ScanRange(-1.0, 2.0)}, in_use=({"A": scan}, {"X": scan}))
        self.assertTrue(dialog.editable)
        self.assertIn(scan, dialog.note_label.text())
        for edit in dialog.range_edits("A"):
            self.assertTrue(edit.isReadOnly())
            self.assertIn(scan, edit.toolTip())
        with self.assertRaises(RuntimeError):
            dialog.set_tick(CONTROL, "A", False)
        with self.assertRaises(RuntimeError):
            dialog.set_range("A", "0", "1")
        dialog.set_range("B", "0", "1")
        dialog.set_all_ticks(CONTROL, False)
        dialog.set_all_ticks(READOUT, False)
        self.assertEqual(dialog.scan_channels(), ScanChannels(control=("A",), readout=("X",)))
        dialog.set_all_to_default()
        self.assertEqual(dialog.scan_ranges(), {"A": ScanRange(-1.0, 2.0)})

    def test_set_all_to_default_empties_every_scan_range(self):
        dialog = self.dialog(scan_ranges={"A": ScanRange(-1.0, 2.0), "B": ScanRange(0.0, None)})
        self.assertTrue(dialog.default_button.isEnabled())
        dialog.default_button.click()
        for name in ("A", "B"):
            self.assertEqual([edit.text() for edit in dialog.range_edits(name)], ["", ""])
        self.assertEqual(dialog.scan_ranges(), {})
        self.assertTrue(dialog.has_changes())
        read_only = self.dialog(closed=("ZMeter is closing",))
        self.assertFalse(read_only.default_button.isEnabled())
        with self.assertRaises(RuntimeError):
            read_only.set_all_to_default()

    def closing(self, dialog, answer):
        """Close the popup with its close button; the unsaved-changes
        question gets ``answer``. Returns the questions asked."""
        asked = []

        def ask(title, text, choices, default):
            asked.append(title)
            self.assertEqual(default, APPLY)
            self.assertIn(answer, [key for key, _label in choices])
            return answer

        dialog.ask = ask
        dialog.show()
        self.app.processEvents()
        dialog.close()
        self.app.processEvents()
        return asked

    def test_closing_without_changes_asks_nothing(self):
        dialog = self.dialog(scan_ranges={"A": ScanRange(0.0, 1.0)})
        dialog.set_range("A", "0.5", "1")
        dialog.set_range("A", "0", "1")  # back to what it opened with
        self.assertEqual(self.closing(dialog, DISCARD), [])
        self.assertEqual(dialog.result(), QtWidgets.QDialog.DialogCode.Rejected)

    def test_closing_with_changes_asks_apply_discard_or_keep_editing(self):
        dialog = self.dialog()
        dialog.set_range("A", "-1", "1")
        self.assertEqual(self.closing(dialog, KEEP_EDITING), ["Unsaved scan settings"])
        self.assertTrue(dialog.isVisible())  # still open, the edit is still there
        self.assertEqual(dialog.range_edits("A")[0].text(), "-1")

        self.closing(dialog, APPLY)
        self.assertFalse(dialog.isVisible())
        self.assertEqual(dialog.result(), QtWidgets.QDialog.DialogCode.Accepted)
        self.assertEqual(dialog.scan_ranges(), {"A": ScanRange(-1.0, 1.0)})

        ticks = self.dialog()
        ticks.set_tick(READOUT, "Y", False)
        ticks.show()
        ticks.ask = lambda *_args: DISCARD
        ticks.reject()  # Cancel and Esc go the same way
        self.assertFalse(ticks.isVisible())
        self.assertEqual(ticks.result(), QtWidgets.QDialog.DialogCode.Rejected)

    def test_apply_with_a_range_that_is_not_valid_keeps_the_popup_open(self):
        dialog = self.dialog()
        dialog.set_range("A", "-50", "1")  # outside the default range
        self.closing(dialog, APPLY)
        self.assertTrue(dialog.isVisible())
        self.assertIn("A:", dialog.problem_label.text())

    def test_read_only_popup_never_asks(self):
        dialog = self.dialog(closed=("ZMeter is closing",))
        self.assertFalse(dialog.has_changes())
        self.assertEqual(self.closing(dialog, DISCARD), [])

    def test_a_device_whose_channels_cannot_be_read_keeps_its_values(self):
        ticks = ScanChannels(control=("A",))
        dialog = ScanSettingsDialog(
            "dev", DeviceChannels(problem="boom"), scan_ranges={"A": ScanRange(0.0, 1.0)}, scan_channels=ticks
        )
        self.addCleanup(dialog.deleteLater)
        self.assertIn("boom", dialog.note_label.text())
        self.assertEqual(dialog.scan_channels(), ticks)
        self.assertEqual(dialog.scan_ranges(), {"A": ScanRange(0.0, 1.0)})

    def tick_buttons(self, dialog):
        buttons = [b for b in dialog.findChildren(QtWidgets.QPushButton) if b.text() in ("Use all", "Use none")]
        self.assertEqual(len(buttons), 4)
        return buttons

    def test_greyed_out_controls_say_why(self):
        # Everything editable: no reason anywhere.
        dialog = self.dialog()
        ok = dialog.buttons.button(QtWidgets.QDialogButtonBox.StandardButton.Ok)
        self.assertEqual(ok.toolTip(), "")
        self.assertIn("Empty every scan range", dialog.default_button.toolTip())
        for button in self.tick_buttons(dialog):
            self.assertTrue(button.isEnabled())
            self.assertEqual(button.toolTip(), "")
        self.assertEqual(dialog.range_edits("A")[0].toolTip(), "")
        # OK greyed out by a range that is not valid.
        dialog.set_range("A", "-20", "")
        self.assertFalse(ok.isEnabled())
        self.assertEqual(ok.toolTip(), dialog.problem())
        dialog.set_range("A", "", "")
        self.assertEqual(ok.toolTip(), "")

        # Read-only while ZMeter closes.
        note = "Nothing can be changed now: ZMeter is closing."
        locked = self.dialog(closed=("ZMeter is closing",))
        for button in self.tick_buttons(locked):
            self.assertFalse(button.isEnabled())
            self.assertEqual(button.toolTip(), note)
        self.assertFalse(locked.default_button.isEnabled())
        self.assertEqual(locked.default_button.toolTip(), note)
        self.assertEqual(locked.range_edits("A")[0].toolTip(), note)

        # Channels that cannot be read: nothing can be changed.
        broken = ScanSettingsDialog("dev", DeviceChannels(problem="boom"), scan_ranges={}, scan_channels=None)
        self.addCleanup(broken.deleteLater)
        for button in (*self.tick_buttons(broken), broken.default_button):
            self.assertFalse(button.isEnabled())
            self.assertEqual(button.toolTip(), "Nothing can be changed here: boom.")


class DeviceManagerScanSettingsTests(WindowTestCase):
    def edit_with(self, edit):
        """Make the next popup run ``edit(dialog)`` and press OK."""

        def run(dialog):
            if isinstance(dialog, ScanSettingsDialog):
                edit(dialog)
                dialog.accept()
                return dialog.result() == QtWidgets.QDialog.DialogCode.Accepted
            return False

        self.window.run_dialog = run

    def test_declarative_channels_with_units_and_maximum_ranges(self):
        self.make([DeviceEntry(name="sim", driver="sim_device", address="SIM::A")])
        channels = self.start.host.channel_info("sim")
        self.assertEqual(channels.control_names, ("channel_A", "channel_B", "ramp_channel_A", "ramp_channel_B"))
        self.assertEqual(channels.control("channel_A"), ControlChannel("channel_A", "V", (-10.0, 10.0), ""))
        self.assertIn("X", channels.readout_names)
        self.assertEqual(
            dict((r.name, r.unit) for r in channels.readouts)["temperature"], "K"
        )
        self.assertIn("spectrum", channels.readout_names)

    def test_added_devices_take_the_channel_defaults(self):
        self.make()
        self.start.channel_defaults["mock_device"] = ScanChannels(control=("channel_A",))
        self.session._channel_defaults["mock_device"] = ScanChannels(control=("channel_A",))
        device = self.window.add("mock_device")
        self.assertEqual(device.entry.scan_channels, ScanChannels(control=("channel_A",)))
        self.assertEqual(
            self.start.manager.snapshot().setter_filters["mock_device_0"], ("channel_A",)
        )

    def test_popup_changes_reach_the_manager_without_a_rebuild_and_are_saved(self):
        self.make([DeviceEntry(name="sim", driver="sim_device", address="SIM::A")])
        self.window.toggle_connection("sim")
        self.wait_status("sim", DeviceStatus.CONNECTED)
        instance = self.start.manager.device_instance("sim")

        def edit(dialog):
            dialog.set_all_ticks(CONTROL, False)
            dialog.set_tick(CONTROL, "channel_A", True)
            dialog.set_range("channel_A", "-1", "")

        self.edit_with(edit)
        self.assertTrue(self.actions("sim").scan_button.isEnabled())
        self.assertTrue(self.window.open_scan_settings("sim"))
        entry = self.session.device("sim").entry
        self.assertEqual(entry.scan_channels.control, ("channel_A",))
        self.assertIsNone(entry.scan_channels.readout)
        self.assertEqual(dict(entry.scan_ranges), {"channel_A": ScanRange(-1.0, None)})
        self.assertIs(self.start.manager.device_instance("sim"), instance)
        self.assertIs(self.session.device("sim").status, DeviceStatus.CONNECTED)
        self.assertEqual(self.start.manager.snapshot().setter_filters["sim"], ("channel_A",))
        self.app.processEvents()
        self.assertIn("unsaved changes", self.window.file_label.text())
        self.window.save()
        saved = json.loads(self.working.read_text(encoding="utf-8"))["devices"][0]
        self.assertEqual(saved["scan_channels"], {"control": ["channel_A"]})
        self.assertEqual(saved["scan_ranges"], {"channel_A": [-1.0, None]})

    def test_ticks_decide_the_main_window_channels_and_ranges_its_limits(self):
        self.make([
            DeviceEntry(
                name="sim",
                driver="sim_device",
                address="SIM::A",
                scan_channels=ScanChannels(control=("channel_A", "channel_B"), readout=("X",)),
                scan_ranges={"channel_A": ScanRange(-1.0, 1.0)},
            ),
            DeviceEntry(name="mock_device_0", driver="mock_device"),
        ])
        self.assertTrue(self.window.enter())
        data = tempfile.TemporaryDirectory()
        self.addCleanup(data.cleanup)
        main = MainWindow(
            info=ScanInfo,
            save_path=data.name,
            device_manager=self.start.manager,
            device_session=self.session,
            device_config_path=self.working,
        )
        self.addCleanup(self.close_main, main)
        self.assertEqual(sorted(main.setter_equipment_info["sim"]), ["channel_A", "channel_B"])
        self.assertEqual(main.getter_equipment_info["sim"], ["X"])
        self.assertIn("channel_A", main.setter_equipment_info["mock_device_0"])
        limits = main.channels.catalog.active_scan_range_limits
        self.assertEqual(limits[("sim", "channel_A")], (-1.0, 1.0))
        self.assertEqual(limits[("sim", "channel_B")], (-10.0, 10.0))  # the default range
        self.assertNotIn(("sim", "ramp_channel_A"), limits)  # not used in scans
        self.assertNotIn(("mock_device_0", "channel_A"), limits)  # nothing declared
        self.assertEqual(main.channel_service.channels_without_scan_limit(["sim_channel_B", "mock_device_0_channel_A"]),
                         ["mock_device_0_channel_A"])
        self.assertFalse(main.channels.service.write("sim_channel_A", 5.0).written)
        self.assertIn("Write refused", main.scan_range_window.log_plainTextEdit.toPlainText())

        # Scan Range window: a change is saved to the working file.
        ranges = main.scan_range_window
        self.assertEqual(ranges.table.rowCount(), 2)
        dialog = ranges.scan_settings_dialog("sim")
        self.addCleanup(dialog.deleteLater)
        self.assertTrue(dialog.editable)
        dialog.set_range("channel_A", "0", "2")
        self.assertTrue(ranges.apply_scan_settings("sim", dialog.scan_ranges(), dialog.scan_channels()))
        self.assertEqual(main.channels.catalog.active_scan_range_limits[("sim", "channel_A")], (0.0, 2.0))
        saved = load_device_config(self.working, self.window.drivers.values())
        self.assertEqual(dict(saved.entry("sim").scan_ranges), {"channel_A": ScanRange(0.0, 2.0)})
        self.assertEqual(saved.entry("sim").scan_channels, self.session.device("sim").entry.scan_channels)

        # A tick taken away removes the channel from the scan menus, unless a
        # window still uses it.
        ticks = ScanChannels(control=("channel_A",), readout=("X",))
        wanted = {"channel_A": ScanRange(0.0, 2.0)}
        with mock.patch.object(
            main.channels.consumer, "references", return_value=("an output of 'Linear'",)
        ):
            self.assertFalse(ranges.apply_scan_settings("sim", wanted, ticks))
        self.assertIn("still used by an output of 'Linear'", ranges.log_plainTextEdit.toPlainText())
        self.assertEqual(main.setter_equipment_info["sim"], ["channel_A", "channel_B"])
        self.assertEqual(self.session.device("sim").entry, saved.entry("sim"))
        self.assertTrue(ranges.apply_scan_settings("sim", wanted, ticks))
        self.assertEqual(main.setter_equipment_info["sim"], ["channel_A"])
        self.assertNotIn(("sim", "channel_B"), main.channels.catalog.active_scan_range_limits)
        saved = load_device_config(self.working, self.window.drivers.values())
        self.assertEqual(saved.entry("sim").scan_channels, ticks)

        # The channel that the running scan writes keeps its range.
        work = RunningWork("the running scan 'map'", written=frozenset({"sim_channel_A"}))
        with mock.patch.object(main.channels.consumer, "running", return_value=(work,)):
            popup = ranges.scan_settings_dialog("sim")
            self.addCleanup(popup.deleteLater)
            self.assertIn("the running scan 'map'", popup.note_label.text())
            self.assertIn("'map' writes sim_channel_A", main.apply_session_scan_settings("sim", {}, ticks))
        self.assertEqual(main.channels.catalog.active_scan_range_limits[("sim", "channel_A")], (0.0, 2.0))

        # A failed save keeps the previous ranges everywhere.
        with mock.patch.object(self.session, "save", side_effect=OSError("disk full")):
            self.assertFalse(ranges.apply_scan_settings("sim", {"channel_A": ScanRange(0.0, 3.0)}, None))
        self.assertEqual(dict(self.session.device("sim").entry.scan_ranges), {"channel_A": ScanRange(0.0, 2.0)})
        self.assertEqual(main.channels.catalog.active_scan_range_limits[("sim", "channel_A")], (0.0, 2.0))
        self.assertEqual(self.session.device("sim").entry.scan_channels, ticks)
        self.assertEqual(main.setter_equipment_info["sim"], ["channel_A"])
        self.assertIn("disk full", ranges.log_plainTextEdit.toPlainText())

    def close_main(self, main):
        main.shutdown_session()
        main.scanlist.hide()
        main.scan_range_window.close()
        main.hide()
        main.deleteLater()
        self.app.processEvents()


if __name__ == "__main__":
    unittest.main()
