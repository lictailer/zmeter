"""Ramps, waits and protection values as saved panel settings (experience
update part 3, item 4.2). Fakes only, no hardware."""

import os
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PyQt6 import QtCore, QtWidgets

from core.device_management.manager import DeviceManager
from core.device_management.registry import DriverRegistry
from core.scanlist import ScanList
from devices.keithley24xx.keithley24xx_hardware import Keithly24xxHardware
from devices.keithley24xx.keithley24xx_main import Keithley24xx
from devices.mfli.MFLI_hardware import MFLIHardware
from devices.mfli.MFLI_main import MFLI
from devices.sp150.sp150_main import SP150
from devices.sr860.sr860_main import SR860
from tests.fake_channel_host import FakeChannelHost, FakeDevice
from tests.test_device_manager import make_config, make_registration
from tests.test_queue_experience import _scan_info
from zcore.channels.output_pair import STEP_PERCENT, STEP_WAIT_MS
from zcore.channels.session_channels import SessionChannels
from zcore.saved_settings import SavedSettings
from zui.panel_settings import PanelSetting, PanelSettingsBox


class Panel(QtWidgets.QWidget):
    panel_changed = QtCore.pyqtSignal(str)


class SettingsCase(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])

    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.folder = Path(folder.name)
        self.saved = SavedSettings(self.folder)
        self.changes = []

    def on_disk(self, name="d"):
        return SavedSettings(self.folder).group("devices", name)

    def shown(self, panel):
        self.addCleanup(panel.deleteLater)
        panel.panel_changed.connect(self.changes.append)
        return panel

    @staticmethod
    def type_in(editor, text):
        editor.setText(text)
        editor.editingFinished.emit()


class SettingsBoxTests(SettingsCase):
    def box(self, apply=None):
        self.applied = []
        setting = PanelSetting("limit", "Current limit", "A", 1e-5, 1e-9, 1.0, apply or self.applied.append)
        return PanelSettingsBox(self.shown(Panel()), (setting,))

    def test_a_number_is_used_saved_and_named(self):
        box = self.box()
        box.use(self.saved.group("devices", "d"))
        self.type_in(box.editors["limit"], "1e-6")
        self.assertEqual(self.applied, [1e-5, 1e-5, 1e-6])
        self.assertEqual(self.on_disk().get("limit"), 1e-6)
        self.assertEqual(self.changes, ["Current limit changed to 1e-06 A"])
        other = self.box()
        other.use(self.on_disk())
        self.assertEqual(other.editors["limit"].text(), "1e-06")
        self.assertEqual(self.applied[-1], 1e-6)

    def test_a_refused_number_changes_nothing(self):
        box = self.box()
        for text in ("2", "abc", "nan", "", "-1"):
            self.type_in(box.editors["limit"], text)
            self.assertEqual(box.editors["limit"].text(), "1e-05")
            self.assertIn("not changed: enter 1e-09 to 1 A", box.message.text())
        self.assertEqual((self.applied, self.changes), ([1e-5], []))

    def test_a_saved_number_out_of_range_gives_the_default_and_a_message(self):
        self.saved.group("devices", "d").set("limit", 50.0)
        box = self.box()
        box.use(self.saved.group("devices", "d"))
        self.assertEqual(self.applied[-1], 1e-5)
        self.assertIn("The default is used", box.message.text())

    def test_a_device_that_does_not_take_it_is_named_and_the_number_is_saved(self):
        apply = mock.Mock(side_effect=[None, None, OSError("no answer")])
        box = self.box(apply)
        box.use(self.saved.group("devices", "d"))
        self.type_in(box.editors["limit"], "0.5")
        self.assertIn("no answer", box.message.text())
        self.assertEqual(self.on_disk().get("limit"), 0.5)


class ManagerTests(SettingsCase):
    def test_a_device_gets_its_group_and_keeps_it_when_renamed(self):
        seen = []

        def factory():
            return SimpleNamespace(use_saved_settings=lambda group: seen.append(group.get("wait")))

        manager = DeviceManager(
            DriverRegistry((make_registration(factory=factory),)), SimpleNamespace(), self.saved
        )
        self.saved.group("devices", "a").set("wait", 3.0)
        manager.build_device(make_config("a"))
        manager.terminate_device("a")
        manager.rename_saved_settings("a", "b")
        manager.build_device(make_config("b"))
        self.assertEqual(seen, [3.0, 3.0])
        self.assertIsNone(self.on_disk("a").get("wait"))
        manager.rename_saved_settings("other", "b")  # the old settings of a name are not taken over
        self.assertIsNone(self.on_disk("b").get("wait"))
        self.saved.group("devices", "a").set("wait", 4.0)
        manager.forget_saved_settings("a")
        self.assertIsNone(self.on_disk("a").get("wait"))


class KeithleyTests(SettingsCase):
    def panel(self):
        panel = self.shown(Keithley24xx(mock.Mock()))
        panel.use_saved_settings(self.saved.group("devices", "d"))
        return panel

    def connected(self, panel):
        instrument = mock.Mock()
        instrument.query.return_value = "1"
        panel.logic.k24xxHardware.visa_runtime.open_resource.return_value.resource = instrument
        panel.logic.initialize("GPIB0::1::INSTR")
        return instrument

    @staticmethod
    def sent(instrument):
        return [call.args[0] for call in instrument.write.call_args_list]

    def test_compliance_is_sent_at_connect_before_the_output_is_on_again(self):
        panel = self.panel()
        self.type_in(panel.settings_box.editors["current_compliance"], "1e-7")
        sent = self.sent(self.connected(panel))
        off = sent.index(":OUTP OFF")
        self.assertIn(":SENS:CURR:PROT 1e-07", sent[off:sent.index(":OUTP ON", off)])
        self.assertIn(":SENS:VOLT:PROT 200", sent[off:sent.index(":OUTP ON", off)])

    def test_connect_and_disconnect_leave_an_output_that_is_on(self):
        panel = self.panel()
        instrument = mock.Mock()
        instrument.query.side_effect = lambda command: {":SOUR:FUNC?": "VOLT\n"}.get(command, "1\n")
        panel.logic.k24xxHardware.visa_runtime.open_resource.return_value.resource = instrument
        panel.logic.initialize("GPIB0::1::INSTR")
        panel.logic.close()
        sent = self.sent(instrument)
        self.assertIn(":SENS:CURR:PROT 1e-05", sent)
        self.assertEqual([text for text in sent if text.startswith((":OUTP", ":SOUR:"))], [])

    def test_an_output_that_was_off_gets_the_compliance_before_it_is_on(self):
        panel = self.panel()
        instrument = mock.Mock()
        instrument.query.side_effect = lambda command: {":SOUR:FUNC?": "VOLT", ":OUTP?": "0"}.get(command, "1")
        panel.logic.k24xxHardware.visa_runtime.open_resource.return_value.resource = instrument
        panel.logic.initialize("GPIB0::1::INSTR")
        sent = self.sent(instrument)
        self.assertLess(sent.index(":SENS:CURR:PROT 1e-05"), sent.index(":OUTP ON"))

    def test_close_is_refused_while_a_scan_uses_the_instrument(self):
        panel = self.panel()
        panel.is_connected = True
        with mock.patch.object(panel.logic, "start") as start:
            panel.stop_scan()
            self.assertFalse(panel.disconnect_btn.isEnabled())
            panel.when_close_clicked()
            start.assert_not_called()
            panel.start_scan()
            self.assertTrue(panel.disconnect_btn.isEnabled())
            panel.when_close_clicked()
            start.assert_called_once()
        panel.is_connected = False

    def test_a_ramp_without_a_readable_start_writes_nothing(self):
        panel = self.panel()
        instrument = self.connected(panel)
        instrument.query.return_value = "overflow"
        instrument.write.reset_mock()
        with self.assertRaisesRegex(RuntimeError, "output was not changed"):
            panel.logic.set_ramp_source_voltage(1.0)
        self.assertEqual([text for text in self.sent(instrument) if text.startswith(":SOUR:")], [])
        errors = []
        panel.logic.sig_error.connect(errors.append)
        panel.logic.do_volt, panel.logic.next_pos = True, 1.0
        panel.logic.run()
        self.assertEqual(len(errors), 1)
        self.assertFalse(panel.logic.do_volt)

    def test_a_reading_does_not_send_the_compliance(self):
        panel = self.panel()
        instrument = self.connected(panel)
        instrument.write.reset_mock()
        panel.logic.get_current()
        panel.logic.get_voltage()
        self.assertEqual(
            self.sent(instrument),
            [':SENS:FUNC "CURR"', ":SENS:CURR:RANG:AUTO ON", ":FORM:ELEM CURR",
             ':SENS:FUNC "VOLT"', ":SENS:VOLT:RANG:AUTO ON", ":FORM:ELEM VOLT"],
        )

    def test_a_change_is_sent_at_once_and_again_after_a_reset(self):
        panel = self.panel()
        instrument = self.connected(panel)
        instrument.write.reset_mock()
        self.type_in(panel.settings_box.editors["current_compliance"], "2e-6")
        self.assertEqual(self.sent(instrument), [":SENS:CURR:PROT 2e-06", ":SENS:VOLT:PROT 200"])
        instrument.write.reset_mock()
        panel.logic.reset()
        self.assertEqual(
            self.sent(instrument),
            [":*RST", ":SENS:CURR:PROT 2e-06", ":SENS:VOLT:PROT 200", ":OUTP ON"],
        )

    def test_a_new_source_function_gets_the_compliance_before_the_output_is_on(self):
        for name in ("volt", "curr"):
            hardware = Keithly24xxHardware(mock.Mock())
            hardware.inst = mock.Mock()
            getattr(hardware, f"set_sour_func_to_{name}")()
            self.assertEqual(
                self.sent(hardware.inst)[-3:],
                [":SENS:CURR:PROT 1e-05", ":SENS:VOLT:PROT 200", ":OUTP ON"],
            )

    def test_the_ramp_rate_and_the_steps_are_saved(self):
        panel = self.panel()
        self.assertEqual((panel.logic.ramp_rate, panel.logic.step_time), (1.0, 0.01))
        panel.ramp_rate.setValue(0.0)
        self.assertGreater(panel.ramp_rate.value(), 0.0)  # not switched off
        panel.ramp_rate.setValue(3.0)
        panel.ramp_rate_pb.click()
        self.type_in(panel.settings_box.editors["ramp_updates"], "50")
        again = self.shown(Keithley24xx(mock.Mock()))
        again.use_saved_settings(self.on_disk())
        self.assertEqual((again.logic.ramp_rate, again.logic.step_time), (3.0, 0.02))
        self.assertIn("3.00e+00", again.ramp_rate_label.text())


class OtherPanelTests(SettingsCase):
    def test_sr860_ramp_rates_are_saved(self):
        panel = self.shown(SR860(mock.Mock()))
        panel.use_saved_settings(self.saved.group("devices", "d"))
        panel.amplitude_ramp_rate_doubleSpinBox.setValue(0.5)
        panel.dc_ramp_rate_doubleSpinBox.setValue(50.0)
        self.assertEqual(
            self.changes, ["amplitude ramp rate changed to 0.5 V/s", "dc ramp rate changed to 50 mV/s"]
        )
        again = self.shown(SR860(mock.Mock()))
        again.use_saved_settings(self.on_disk())
        self.assertEqual(again.logic.amplitude_ramp_rate_v_per_s, 0.5)
        self.assertEqual(again.logic.dc_level_ramp_rate_mv_per_s, 50.0)

    def test_sp150_waits_may_be_zero(self):
        panel = self.shown(SP150(hardware=mock.Mock()))
        panel.use_saved_settings(self.saved.group("devices", "d"))
        self.assertEqual((panel.logic.downward_settle_s, panel.logic.upward_settle_s), (10.0, 1.0))
        self.type_in(panel.settings_box.editors["downward_settle_s"], "0")
        self.assertEqual(panel.logic.downward_settle_s, 0.0)
        self.assertEqual(self.on_disk().get("downward_settle_s"), 0.0)

    def test_mfli_ramp_rate(self):
        panel = MFLI()
        self.shown(panel)
        self.addCleanup(panel.logic.terminate)
        panel.use_saved_settings(self.saved.group("devices", "d"))
        self.type_in(panel.settings_box.editors["ramp_rate"], "0")
        self.assertIn("enter 0.01 to 100 V/s", panel.settings_box.message.text())
        self.type_in(panel.settings_box.editors["ramp_rate"], "50")
        self.assertEqual(panel.logic._worker.hardware.ramp_rate_v_per_s, 50.0)

    def test_mfli_moves_at_the_rate(self):
        hardware = MFLIHardware()
        written = []
        with mock.patch.object(hardware, "_double", return_value=0.0), \
                mock.patch.object(hardware, "_check_headroom"), \
                mock.patch.object(hardware, "cancel", mock.Mock(is_set=lambda: False)), \
                mock.patch.object(hardware, "_write", side_effect=lambda _node, value: written.append(value)):
            hardware.ramp_rate_v_per_s = 25.0
            hardware._ramp_voltage("sigouts/0/offset", None, 1.0)
        self.assertEqual(written, [0.25, 0.5, 0.75, 1.0])


class QueueWaitTests(SettingsCase):
    def scan_list(self):
        scan_list = ScanList(info=_scan_info(), saved_settings=SavedSettings(self.folder).group("queue"))
        self.addCleanup(scan_list.deleteLater)
        return scan_list

    def test_the_wait_is_saved(self):
        first = self.scan_list()
        self.assertEqual((first.queue_wait_spinBox.value(), first.logic.wait_between_items_s), (2.0, 2.0))
        first.queue_wait_spinBox.setValue(0.0)
        self.assertEqual(self.scan_list().logic.wait_between_items_s, 0.0)


class RampStepTests(SettingsCase):
    def pair(self, kind="linear"):
        host = FakeChannelHost({name: FakeDevice() for name in "ab"})
        channels = SessionChannels(host)
        self.addCleanup(channels.close)
        entry = channels.artificial.entries[0]
        if kind != entry.type:
            entry = channels.change_artificial(lambda: channels.artificial.create(kind))
        return entry.channel

    def test_the_steps_of_a_move_follow_the_settings(self):
        for kind, target in (("linear", "n"), ("polar", "along")):
            channel = self.pair(kind)
            config = {**channel.to_config(), "original_channels": {"x": "a_A", "y": "b_A"}, "readbacks": {}}
            self.assertEqual(config["ramp_steps"], {"step_percent": 1.0, "wait_ms": 20.0})
            counts = []
            for percent in (1.0, 10.0):
                channel.apply_config({**config, "ramp_steps": {"step_percent": percent, "wait_ms": 0}})
                self.assertEqual(channel.to_config()["ramp_steps"], {"step_percent": percent, "wait_ms": 0.0})
                states = []
                with mock.patch.object(channel, "_write_original_channel_pair", lambda *args: states.append(args) or [True, True]):
                    channel.set_channel_value(target, 0.0)
                    states.clear()
                    began = time.monotonic()
                    channel.set_channel_value(target, 0.9)
                self.assertLess(time.monotonic() - began, 0.5)
                counts.append(len(states))
            self.assertGreater(counts[0], 5 * counts[1], (kind, counts))
            self.assertGreater(counts[1], 0)

    def test_older_configs_get_the_defaults_and_wrong_ones_are_refused(self):
        channel = self.pair()
        config = channel.to_config()
        del config["ramp_steps"]
        channel.apply_config(config)
        self.assertEqual((channel.ramp_step_percent, channel.ramp_wait_ms), (STEP_PERCENT[1], STEP_WAIT_MS[1]))
        for steps in ({"step_percent": 50}, {"step_percent": 0}, {"wait_ms": -1}, {"wait_ms": float("nan")}):
            with self.assertRaisesRegex(ValueError, "must be"):
                channel.draft({**config, "ramp_steps": steps})


if __name__ == "__main__":
    unittest.main()
