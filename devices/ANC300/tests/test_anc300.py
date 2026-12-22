"""Only a simulated controller and offscreen widgets; no real port is opened."""
import math
import os
from pathlib import Path
import random
import sys
import time
import unittest
from unittest import mock

import numpy as np

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
from PyQt6 import QtCore, QtWidgets

sys.path.insert(0, str(Path(__file__).parent))
from fake_anc300 import FakeAnc300

from core.scan_logic import ScanLogic
from devices.ANC300 import anc300_hardware, anc300_logic
from devices.ANC300.anc300_hardware import Anc300Hardware, CommandRejected, LinkError
from devices.ANC300.anc300_logic import Anc300Logic, MotionStopped, steps_to_target
from devices.ANC300.anc300_main import ANC300

OUTPUT_COMMANDS = ("setm", "setv", "setf", "setdci", "stepu", "stepd")


def connected_logic(enabled=True, **fake_arguments):
    fake = FakeAnc300(**fake_arguments)
    fake.speedup = 1000
    logic = Anc300Logic(Anc300Hardware(serial_factory=fake.open))
    logic.logged = []
    logic.sig_log.connect(lambda level, message: logic.logged.append((level, message)),
                          QtCore.Qt.ConnectionType.DirectConnection)
    logic.connect("FAKE")
    if enabled:
        for axis in (3, 4, 5):
            fake.axes[axis]["mode"] = "stp"
    fake.commands.clear()
    return logic, fake


class StepCountTests(unittest.TestCase):
    def test_nearest_step_and_ties_do_not_depend_on_direction(self):
        self.assertEqual(steps_to_target(0, 9.6, 1), 10)
        self.assertEqual(steps_to_target(10, 0.4, 1), -10)
        for target in (2.5, 3.5, -2.5):
            reached = {start + steps_to_target(start, target, 1) for start in (-20, 0, 2, 3, 4, 20)}
            self.assertEqual(reached, {math.ceil(target)})

    def test_down_ratio_uses_more_steps(self):
        self.assertEqual(steps_to_target(90, 0, 0.9), -100)
        self.assertEqual(steps_to_target(0, 90, 0.9), 90)
        self.assertEqual(steps_to_target(2, 0, 0.9), -2)  # 2.22 steps

    def test_error_stays_within_half_a_step_and_never_adds_up(self):
        rng = random.Random(1)
        for ratio in (1.0, 0.9, 0.873, 1.15):
            position, up, down = 0.0, 0, 0
            for _ in range(5000):
                target = rng.uniform(-300, 300)
                steps = steps_to_target(position, target, ratio)
                up, down = up + max(steps, 0), down + max(-steps, 0)
                position = round(position + (steps if steps > 0 else steps * ratio), 6)
                self.assertLessEqual(abs(position - target), max(1, ratio) / 2 + 1e-5)
            self.assertAlmostEqual(position, up - down * ratio, places=2)


class ConnectionTests(unittest.TestCase):
    def test_connect_and_disconnect_change_no_output(self):
        fake = FakeAnc300()
        logic = Anc300Logic(Anc300Hardware(serial_factory=fake.open))
        self.assertIs(logic.connect(" COM6 ".strip()), True)
        self.assertEqual((fake.open_arguments["port"], fake.open_arguments["baudrate"]), ("COM6", 38400))
        self.assertEqual(fake.commands[:2], ["echo off", "ver"])
        logic.disconnect()
        self.assertEqual(fake.sent(*OUTPUT_COMMANDS), [])
        self.assertTrue(fake.closed)
        self.assertFalse(logic.connected)

    def test_another_instrument_or_silent_port_is_refused_and_closed(self):
        fake = FakeAnc300()
        fake.version = ("Some other instrument",)
        logic = Anc300Logic(Anc300Hardware(serial_factory=fake.open))
        with self.assertRaisesRegex(RuntimeError, "not an ANC300"):
            logic.connect("FAKE")
        self.assertTrue(fake.closed)
        fake = FakeAnc300()
        fake.mute = {"echo"}
        with mock.patch.object(anc300_hardware.Anc300Hardware.query, "__defaults__", (0.02,)):
            with self.assertRaisesRegex(LinkError, "No answer"):
                Anc300Logic(Anc300Hardware(serial_factory=fake.open)).connect("FAKE")
        self.assertTrue(fake.closed)
        with self.assertRaisesRegex(ValueError, "COM port"):
            Anc300Logic(Anc300Hardware(serial_factory=fake.open)).connect("")

    def test_swapped_modules_are_reported(self):
        logic, _fake = connected_logic(stepper_axes=(1, 2, 3), scanner_axes=(4, 5))
        warned = {message[:6] for level, message in logic.logged if level == "WARNING"}
        self.assertEqual(warned, {"Axis 1", "Axis 2", "Axis 4", "Axis 5"})


class MotionTests(unittest.TestCase):
    def test_move_waits_for_the_steps_and_counts_them(self):
        logic, fake = connected_logic()
        fake.speedup = 1
        started = time.monotonic()
        self.assertEqual(logic.set_x(50), 50)
        self.assertGreaterEqual(time.monotonic() - started, 0.05)
        self.assertEqual(fake.commands, ["getm 3", "getv 3", "getf 3", "stepu 3 50", "stepw 3"])
        logic.set_y(-7)
        logic.set_z(3)
        self.assertEqual((logic.get_x(), logic.get_y(), logic.get_z()), (50, -7, 3))
        self.assertEqual([fake.net_steps(axis) for axis in (3, 4, 5)], [50, -7, 3])

    def test_fractional_targets_do_not_drift(self):
        logic, fake = connected_logic()
        for _sweep in range(5):
            for target in np.linspace(0, 100, 31):
                logic.set_x(target)
                self.assertLessEqual(abs(fake.net_steps(3) - target), 0.5)
        self.assertEqual(logic.set_x(0), 0)
        self.assertEqual(fake.net_steps(3), 0)

    def test_ratio_corrects_the_way_back(self):
        logic, fake = connected_logic()
        logic.change_ratio("x", 0.9)
        logic.set_x(90)
        self.assertAlmostEqual(logic.set_x(0), 0)
        self.assertEqual((fake.axes[3]["up"], fake.axes[3]["down"]), (90, 100))
        self.assertAlmostEqual(logic.step_by("x", -10), -9)
        for invalid in (0, -1, math.nan, 20):
            with self.assertRaises(ValueError):
                logic.change_ratio("x", invalid)

    def test_same_position_sends_nothing(self):
        logic, fake = connected_logic()
        logic.set_x(0.4)
        self.assertEqual(fake.commands, [])

    def test_long_move_is_split_and_stop_keeps_a_valid_count(self):
        logic, fake = connected_logic()

        def stop_after_second_piece(command):
            if len(fake.sent("stepu")) == 2:
                logic.force_stop()
        fake.on_command = stop_after_second_piece
        with self.assertRaises(MotionStopped):
            logic.set_x(1000)
        self.assertEqual(fake.sent("stepu"), ["stepu 3 200"] * 2)  # 0.2 s at 1000 Hz
        self.assertEqual((logic.get_x(), fake.net_steps(3)), (400, 400))
        fake.on_command = None
        self.assertEqual(logic.set_x(1000), 1000)
        self.assertEqual(fake.net_steps(3), 1000)

    def test_stop_ends_one_queued_set_only(self):
        logic, fake = connected_logic()
        logic.stop_motion()  # Nothing is running.
        self.assertEqual(logic.set_x(5), 5)
        fake.on_command = lambda command: command.startswith("stepu") and logic.stop_motion()
        with self.assertRaises(MotionStopped):
            logic.set_x(1000)
        fake.on_command = None
        self.assertEqual(logic.set_x(1000), 1000)

    def test_stop_during_a_scan_holds_until_the_scan_has_ended(self):
        logic, fake = connected_logic()
        logic.stop_scan()
        logic.force_stop()
        for _ in range(2):
            with self.assertRaises(MotionStopped):
                logic.set_x(5)
        self.assertEqual(fake.sent("stepu"), [])
        logic.start_scan()
        self.assertEqual(logic.set_x(5), 5)

    def test_wrong_mode_or_high_voltage_refuses_before_stepping(self):
        logic, fake = connected_logic(enabled=False)
        with self.assertRaisesRegex(RuntimeError, r"x \(axis 3\) is in gnd mode"):
            logic.set_x(5)
        fake.axes[3].update(mode="stp", voltage=70.0)
        with self.assertRaisesRegex(RuntimeError, "above the 60 V limit"):
            logic.set_x(5)
        self.assertEqual(fake.sent(*OUTPUT_COMMANDS), [])
        self.assertEqual(logic.get_x(), 0)

    def test_rejected_step_keeps_the_count(self):
        logic, fake = connected_logic()
        logic.stop_scan()
        logic.set_x(5)
        fake.axes[3]["mode"] = "gnd"  # Grounded on the front panel during the scan.
        with self.assertRaisesRegex(RuntimeError, "did not step"):
            logic.set_x(10)
        self.assertEqual(logic.get_x(), 5)
        fake.axes[3]["mode"] = "stp"
        self.assertEqual(logic.set_x(10), 10)

    def test_lost_answer_marks_only_that_axis_unknown_until_set_zero(self):
        logic, fake = connected_logic()
        logic.set_y(4)
        fake.mute = {"stepw"}
        with mock.patch.object(anc300_hardware, "COMMAND_TIMEOUT_S", 0.02):
            with self.assertRaises(LinkError):
                logic.set_x(5)
        fake.mute = set()
        self.assertTrue(math.isnan(logic.get_x()))
        steps = fake.sent("stepu", "stepd")
        with self.assertRaisesRegex(RuntimeError, "Set zero"):
            logic.set_x(6)
        self.assertEqual(fake.sent("stepu", "stepd"), steps)
        self.assertEqual(logic.set_y(6), 6)
        logic.zero_position("x")
        self.assertEqual(logic.set_x(2), 2)

    def test_late_answer_is_not_taken_for_the_next_command(self):
        logic, fake = connected_logic()
        hardware = logic.hardware
        with self.assertRaises(LinkError):
            fake.axes[3]["busy_until"] = time.monotonic() + 0.05
            hardware.query("stepw 3", 0.01)
        self.assertEqual(hardware.read_voltage(3), 30)
        self.assertEqual(hardware.read_mode(3), "stp")

    def test_settings_are_checked_once_per_scan(self):
        logic, fake = connected_logic()
        logic.stop_scan()
        for target in (1, 2, 3):
            logic.set_x(target)
        self.assertEqual(len(fake.sent("getm")), 1)
        logic.start_scan()
        logic.set_x(4)
        self.assertEqual(len(fake.sent("getm")), 2)

    def test_invalid_targets(self):
        logic, fake = connected_logic()
        for invalid in (math.nan, math.inf, True, "far"):
            with self.assertRaises(ValueError):
                logic.set_x(invalid)
        self.assertEqual(fake.commands, [])


class SettingsTests(unittest.TestCase):
    def test_enable_all_and_ground_all(self):
        logic, fake = connected_logic(enabled=False)
        logic.set_enable_all(1)
        self.assertEqual([fake.axes[axis]["mode"] for axis in range(1, 6)], ["inp", "inp", "stp", "stp", "stp"])
        self.assertEqual([fake.axes[axis]["dcin"] for axis in (1, 2)], ["on", "on"])
        fake.commands.clear()
        logic.set_enable_all(1.0)  # Already enabled: nothing is switched again.
        self.assertEqual(fake.sent(*OUTPUT_COMMANDS), [])
        logic.set_x(3)
        logic.set_ground_all(np.float64(1))
        self.assertEqual({axis["mode"] for axis in fake.axes.values()}, {"gnd"})
        self.assertEqual(logic.get_x(), 3)

    def test_only_one_acts(self):
        logic, fake = connected_logic(enabled=False)
        for value in (0, 2, 0.5, -1):
            for setter in (logic.set_ground_all, logic.set_enable_all):
                with self.assertRaisesRegex(ValueError, "accepts only 1"):
                    setter(value)
        self.assertEqual(fake.commands, [])

    def test_ground_all_continues_after_a_failing_axis_and_after_stop(self):
        logic, fake = connected_logic()
        logic.set_enable_all(1)
        fake.reject = {"setm 3 gnd"}
        logic.force_stop()
        with self.assertRaisesRegex(RuntimeError, "axis 3"):
            logic.set_ground_all(1)
        self.assertEqual([fake.axes[axis]["mode"] for axis in range(1, 6)], ["gnd", "gnd", "stp", "gnd", "gnd"])

    def test_update_sends_changes_and_reads_everything_back(self):
        logic, fake = connected_logic(enabled=False)
        shown = []
        logic.sig_settings.connect(lambda settings, _discard: shown.append(settings))
        logic.update_settings({4: {"voltage": 45.5, "frequency": 500, "mode": "stp"},
                               1: {"dc_input": True, "mode": "inp"}})
        self.assertEqual(fake.sent(*OUTPUT_COMMANDS),
                         ["setv 4 45.500", "setf 4 500", "setm 4 stp", "setm 1 inp", "setdci 1 on"])
        self.assertEqual(shown[-1][4], {"mode": "stp", "voltage": 45.5, "frequency": 500})
        self.assertEqual(shown[-1][1], {"mode": "inp", "dc_input": True})
        logic.update_settings({1: {"mode": "gnd", "dc_input": False}})
        self.assertEqual(fake.sent(*OUTPUT_COMMANDS)[-2:], ["setdci 1 off", "setm 1 gnd"])

    def test_one_invalid_field_sends_nothing(self):
        logic, fake = connected_logic()
        for bad in ({4: {"voltage": 60.1}}, {4: {"voltage": -1}}, {4: {"frequency": 0}}, {4: {"frequency": 10001}},
                    {4: {"mode": "inp"}}, {1: {"mode": "stp"}}, {1: {"voltage": 10}}, {6: {"mode": "gnd"}}):
            with self.assertRaisesRegex(ValueError, "Nothing was sent"):
                logic.update_settings({3: {"voltage": 40}, **bad})
        self.assertEqual(fake.commands, [])

    def test_failed_update_shows_the_real_settings(self):
        logic, fake = connected_logic()
        shown = []
        logic.sig_settings.connect(lambda settings, discard: shown.append((settings, discard)))
        fake.reject = {"setf"}
        with self.assertRaises(CommandRejected):
            logic.update_settings({3: {"voltage": 40, "frequency": 500}})
        settings, discard = shown[-1]
        self.assertEqual((settings[3]["voltage"], settings[3]["frequency"], discard), (40, 1000, False))


class Lab:
    """The part of MainWindow that ScanLogic uses, routed to one ANC300 and one detector."""
    artificial_channels = ()

    def __init__(self, logic, fake):
        self.logic, self.fake = logic, fake
        self.equips = {"anc300": object(), "det": object()}
        self.artificial_channel_logic = self

    def consume_skip_read_for_scan(self): return False
    def has_artificial_channel(self, _channel): return False

    def write_info(self, value, channel):
        getattr(self.logic, "set_" + channel.removeprefix("anc300_"))(value)
        return True

    def read_info(self, channel):
        if channel == "det_position":
            return float(self.fake.net_steps(3))
        return getattr(self.logic, "get_" + channel.removeprefix("anc300_"))()


class ScanTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])

    def test_map_returns_to_the_same_columns_every_row(self):
        logic, fake = connected_logic(enabled=False)
        x, y = np.linspace(0, 25, 11), np.linspace(0, 8, 4)  # 2.5 and 2.67 steps per point

        def level(channel, values, getters, before=(), after=()):
            return {"setters": {"setter0": {"channel": channel}}, "getters": getters,
                    "setting_array": np.array([values]), "settle_time": 0.0, "start_wait_time": 0.0,
                    "manual_set_before": list(before), "manual_set_after": list(after)}
        scan = ScanLogic(main_window=Lab(logic, fake))
        scan.initialize_scan_data({"levels": {
            "level0": level("anc300_x", x, ["anc300_x", "det_position"]),
            "level1": level("anc300_y", y, ["anc300_y"],
                            [{"anc300_enable_all": 1}], [{"anc300_ground_all": 1}])}})
        logic.stop_scan()
        scan.looping(1)
        logic.start_scan()
        counted, actual = scan.level_data_arrays[0]
        np.testing.assert_array_equal(counted, actual)
        np.testing.assert_array_equal(actual, np.tile(np.floor(x + 0.5), (4, 1)))
        np.testing.assert_array_equal(scan.level_data_arrays[1][0], np.floor(y + 0.5))
        self.assertEqual({axis["mode"] for axis in fake.axes.values()}, {"gnd"})

    def test_channels_are_exactly_the_planned_ones(self):
        from core.mainWindow import MainWindow
        logic, _fake = connected_logic()
        window = MainWindow.__new__(MainWindow)
        names = [name for name in dir(logic) if name.startswith(("set_", "get_"))]
        setters = {name[4:] for name in names if name.startswith("set_")
                   and MainWindow._is_valid_setter(window, getattr(logic, name))}
        getters = {name[4:] for name in names if name.startswith("get_")
                   and MainWindow._is_valid_getter(window, getattr(logic, name))}
        self.assertEqual(setters, {"x", "y", "z", "ground_all", "enable_all"})
        self.assertEqual(getters, {"x", "y", "z"})
        self.assertEqual(len(names), 8)


class PanelTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])

    def setUp(self):
        self.fake = FakeAnc300()
        self.fake.speedup = 1000
        self.panel = ANC300(Anc300Hardware(serial_factory=self.fake.open))
        self.addCleanup(self.panel.deleteLater)
        self.addCleanup(self.panel.terminate_dev)

    def wait(self):
        deadline = time.monotonic() + 5
        while self.panel.logic.is_busy() or self.panel._busy:
            self.assertLess(time.monotonic(), deadline)
            self.app.processEvents()
            time.sleep(0.001)
        self.app.processEvents()

    def connect(self):
        self.panel.connect_button.click()
        self.wait()
        self.fake.commands.clear()

    def field(self, axis, setting):
        return self.panel.fields[axis, setting]

    def test_default_port_and_connect_shows_device_settings(self):
        self.assertEqual(self.panel.address_lineEdit.text(), "COM6")
        self.assertFalse(self.panel.controls.isEnabled())
        self.fake.axes[4]["voltage"] = 72.5  # Above the limit, still shown as it is.
        self.connect()
        self.assertEqual(self.field(4, "voltage").value(), 72.5)
        self.assertEqual(self.field(3, "frequency").value(), 1000)
        self.assertEqual(self.field(1, "dc_input").value(), "off")
        self.assertEqual(self.panel.edited_settings(), {})
        self.assertTrue(self.panel.controls.isEnabled())

    def test_update_sends_only_edited_fields(self):
        self.connect()
        self.field(3, "voltage").widget.setValue(42)
        self.field(1, "mode").widget.setCurrentText("inp")
        self.field(1, "dc_input").widget.setCurrentText("on")
        self.assertTrue(self.field(3, "voltage").widget.styleSheet())
        self.assertFalse(self.field(3, "frequency").widget.styleSheet())
        self.assertEqual(self.fake.commands, [])
        self.panel.update_button.click()
        self.wait()
        self.assertEqual(self.fake.sent(*OUTPUT_COMMANDS), ["setv 3 42.000", "setm 1 inp", "setdci 1 on"])
        self.assertEqual(self.panel.edited_settings(), {})
        self.assertFalse(self.field(3, "voltage").widget.styleSheet())

    def test_too_high_voltage_is_refused_and_stays_marked(self):
        self.connect()
        self.field(3, "voltage").widget.setValue(61)
        self.field(4, "voltage").widget.setValue(50)
        self.panel.update_button.click()
        self.wait()
        self.assertEqual(self.fake.sent(*OUTPUT_COMMANDS), [])
        self.assertIn("Nothing was sent. Axis 3", self.panel.log.toPlainText())
        self.assertEqual(self.panel.edited_settings(), {3: {"voltage": 61}, 4: {"voltage": 50}})

    def test_sync_shows_front_panel_changes_and_discards_edits(self):
        self.connect()
        self.field(3, "voltage").widget.setValue(50)
        self.fake.axes[4]["frequency"] = 250
        self.fake.axes[2]["mode"] = "off"  # Offset mode, only reachable on the front panel.
        self.panel.sync_button.click()
        self.wait()
        self.assertEqual(self.field(3, "voltage").value(), 30)
        self.assertEqual(self.field(4, "frequency").value(), 250)
        self.assertEqual(self.field(2, "mode").value(), "off")
        self.assertEqual(self.panel.edited_settings(), {})
        self.assertEqual(self.fake.sent(*OUTPUT_COMMANDS), [])

    def test_enable_all_keeps_unsent_voltage_edit(self):
        self.connect()
        self.field(3, "voltage").widget.setValue(50)
        self.panel.enable_button.click()
        self.wait()
        self.assertEqual(self.field(3, "mode").value(), "stp")
        self.assertEqual(self.panel.edited_settings(), {3: {"voltage": 50}})

    def test_move_step_and_zero_buttons(self):
        self.connect()
        self.panel.enable_button.click()
        self.wait()
        self.panel.target_spinboxes["z"].setValue(12)
        self.panel._move("z")
        self.wait()
        self.panel._step("z", -1)
        self.wait()
        self.assertEqual(self.panel.position_labels["z"].text(), "2")
        self.assertEqual(self.fake.net_steps(5), 2)
        self.panel.logic.submit(self.panel.logic.zero_position, "z")
        self.wait()
        self.assertEqual(self.panel.position_labels["z"].text(), "0")

    def test_scan_locks_the_panel_but_not_stop(self):
        self.connect()
        self.panel.stop_scan()
        self.app.processEvents()
        for widget in (self.panel.controls, self.panel.enable_button, self.panel.disconnect_button):
            self.assertFalse(widget.isEnabled())
        self.assertTrue(self.panel.stop_button.isEnabled())
        self.assertFalse(self.panel.logic.submit(self.panel.logic.sync_from_device))
        self.panel.start_scan()
        self.app.processEvents()
        self.assertTrue(self.panel.controls.isEnabled())

    def test_scan_start_is_refused_while_a_panel_move_runs(self):
        self.connect()
        self.fake.axes[3].update(mode="stp", frequency=2)
        self.fake.speedup = 1
        self.panel._step("x", 1)
        self.panel.step_spinboxes["x"].setValue(10)
        while not self.fake.sent("stepw"):
            time.sleep(0.001)
        with mock.patch.object(anc300_logic, "CHUNK_S", 0.02):
            with self.assertRaisesRegex(RuntimeError, "still active"):
                self.panel.stop_scan()
        self.assertFalse(self.panel.logic.scan_active)
        self.panel.force_stop()
        self.wait()

    def test_wheel_does_not_change_a_field(self):
        self.connect()
        widget = self.field(3, "voltage").widget
        event = mock.Mock()
        event.type.return_value = QtCore.QEvent.Type.Wheel
        self.assertTrue(self.panel.eventFilter(widget, event))

    def test_registration_never_opens_a_port_and_blank_address_keeps_default(self):
        from core.device_management.registrations import anc300_registration
        registration = anc300_registration()
        with mock.patch.object(Anc300Hardware, "connect", side_effect=AssertionError("Real port forbidden")):
            panel = registration.factory()
            self.addCleanup(panel.deleteLater)
            registration.configure_instance(panel, {"address": ""})
            self.assertEqual(panel.address_lineEdit.text(), "COM6")
            registration.configure_instance(panel, {"address": "COM9"})
            self.assertEqual(panel.address_lineEdit.text(), "COM9")
            self.assertIs(registration.startup_connect(panel, {"address": ""}, 1000), False)
            self.assertFalse(registration.is_connected(panel))
            self.assertFalse(registration.is_busy(panel))
            self.assertTrue(registration.terminate(panel))


if __name__ == "__main__":
    unittest.main()
