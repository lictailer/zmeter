"""Settings changed on a device panel while a scan uses the device: they reach
the driver, take turns with the scan, and the scan writes them to its log."""

import os
import threading
import time
import unittest
from types import SimpleNamespace
from unittest import mock

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PyQt6 import QtCore, QtWidgets

from core.scan import Scan
from core.shared_runtime.visa import VisaRuntime
from devices.andor.andor_main import Andor
from devices.hp34401a.hp34401a_main import HP34401A
from devices.keithley24xx.keithley24xx_logic import Keithley24xxLogic
from devices.ni6423.ni6423_main import NI6423
from devices.nidaq.nidaq_main import NIDAQ
from devices.pem100.pem100_main import PEM100
from devices.sp150.sp150_main import SP150
from devices.sr830.sr830_hardware import SR830_Hardware
from devices.sr830.sr830_main import SR830
from devices.sr860.sr860_main import SR860
from devices.tlpm.tlpm_main import TLPM
from zui.panel_changes import PAUSED_TEXT, change_text

APP = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])


class _NoVisa:
    def list_resources(self, _query="?*::INSTR"):
        return ()

    def close(self):
        return None


def wait_for(predicate, timeout_s=5.0):
    until = time.monotonic() + timeout_s
    while not predicate():
        if time.monotonic() > until:
            return False
        APP.processEvents()
        time.sleep(0.005)
    return True


class ChangeTextTests(unittest.TestCase):
    def test_changes_and_readings(self):
        for job, value, expected in (
            ("set_time_constant", "1 s", "time constant changed to 1 s"),
            ("write_display_on", False, "display on changed to off"),
            ("set_wavelength", (633.0,), "wavelength changed to 633"),
            ("set_auto_phase", None, "auto phase"),
            ("home", (), "home"),
            ("move_to", (1.5, True), "move to 1.5 on"),
            ("get_X", None, ""),
            ("read_AO", None, ""),
            ("connect", None, ""),
            ("disconnect", None, ""),
        ):
            with self.subTest(job=job):
                self.assertEqual(change_text(job, value), expected)


class PanelDuringScanTests(unittest.TestCase):
    def panel(self, panel_type, *args):
        panel = panel_type(*args)
        self.addCleanup(panel.deleteLater)
        for timer in panel.findChildren(QtCore.QTimer):
            timer.stop()
        self.changes = []
        self.slot_threads = set()

        def record(text):
            self.slot_threads.add(threading.get_ident())
            self.changes.append(text)

        panel.panel_changed.connect(record)
        return panel

    def runtime(self):
        runtime = VisaRuntime(manager_factory=_NoVisa)
        self.addCleanup(runtime.shutdown)
        return runtime

    def expect(self, *changes):
        self.assertTrue(wait_for(lambda: len(self.changes) >= len(changes)), self.changes)
        self.assertEqual(self.changes, list(changes))
        self.assertEqual(self.slot_threads, {threading.get_ident()})
        self.changes.clear()

    def expect_nothing(self, panel):
        self.assertTrue(wait_for(lambda: not panel.logic.isRunning()))
        APP.processEvents()
        self.assertEqual(self.changes, [])

    def test_lock_ins(self):
        for panel_type, write, arguments in (
            (SR830, "set_sensitivity", {}),
            (SR860, "sensitivity", {"write": True}),
        ):
            with self.subTest(panel=panel_type.__name__):
                panel = self.panel(panel_type, self.runtime())
                logic = panel.logic
                logic.hardware = hardware = mock.Mock()
                logic.connected = True
                self.assertTrue(panel.stop_scan())
                self.assertFalse(panel.scan_label.isHidden())
                self.assertEqual(panel.scan_label.text(), PAUSED_TEXT)

                combo = panel.sensitivity_comboBox
                index = (combo.currentIndex() + 1) % combo.count()
                combo.setCurrentIndex(index)
                self.expect(f"sensitivity changed to {combo.itemText(index)}")
                getattr(hardware, write).assert_called_once_with(index, **arguments)

                logic.job = "get_X"
                logic.start()
                self.expect_nothing(panel)
                hardware.get_X.assert_not_called()

                # A setting the instrument refused is not a change.
                getattr(hardware, write).side_effect = OSError("offline")
                combo.setCurrentIndex(0 if index else 1)
                self.expect_nothing(panel)

                self.assertTrue(panel.start_scan())
                self.assertTrue(panel.scan_label.isHidden())
                logic.connected = False
                logic.hardware = None

    def test_multimeter(self):
        panel = self.panel(HP34401A, self.runtime())
        panel.logic._hardware = hardware = mock.Mock()
        panel.logic._connected = True
        panel.stop_scan()
        panel.write_NPLC(10.0)
        self.assertTrue(wait_for(lambda: bool(self.changes)))
        self.assertTrue(self.changes[0].startswith("NPLC changed to 10"), self.changes)
        self.changes.clear()
        panel.logic.job = "get_dc_voltage"
        panel.logic.start()
        self.expect_nothing(panel)
        self.assertNotIn("dc_voltage", " ".join(map(str, hardware.mock_calls)))
        panel.logic._connected = False
        panel.logic._hardware = None

    def test_nidaq_outputs(self):
        panel = self.panel(NIDAQ)
        logic = panel.logic
        logic.daq = daq = mock.Mock()
        daq.read_mult_AI_task.return_value = 0.0
        logic.dev_name = "Dev1"
        logic.is_initialized = True
        logic.AO_channels = ["AO0", "AO1"]
        logic.target_AO = {"AO0": 0.0, "AO1": 0.0}
        panel.stop_scan()
        logic.set_AO0(0.5)  # the scan
        panel.step_doubleSpinBox.setValue(0.1)
        step = panel.step_doubleSpinBox.value()
        self.assertTrue(panel.when_pm_button_clicked(0, "p"))
        self.expect(f"AO0 changed to {0.5 + step:.6g} V")
        self.assertAlmostEqual(daq.write_single_AO_task.call_args.args[1], 0.5 + step)
        self.assertFalse(panel.read_all_AO())
        # An output not written since the connect: + starts from its reading,
        # not from 0 V. Without a reading nothing is written.
        panel.step_doubleSpinBox_2.setValue(0.1)
        step = panel.step_doubleSpinBox_2.value()
        logic.target_AO["AO1"] = None
        written = daq.write_single_AO_task.call_count
        self.assertFalse(panel.when_pm_button_clicked(1, "p"))
        self.assertEqual(daq.write_single_AO_task.call_count, written)
        logic.readback_AO["AO1"] = 3.0
        self.assertTrue(panel.when_pm_button_clicked(1, "m"))
        self.expect(f"AO1 changed to {3.0 - step:.6g} V")
        logic.is_initialized = False

    def test_ni6423_outputs(self):
        panel = self.panel(NI6423)
        logic = panel.logic
        logic.daq = mock.Mock()
        logic.is_initialized = True
        panel.stop_scan()
        logic.write_ao_channel("AO0", 0.5)  # the scan
        panel.ao_feedback_values["AO0"] = -3.0  # read before the scan
        panel.ao_step_spinboxes[0].setValue(0.1)
        step = panel.ao_step_spinboxes[0].value()
        panel.when_pm_button_clicked(0, "p")
        self.expect(f"AO0 changed to {0.5 + step:.6g} V")
        # An output not written since the connect: + starts from its reading,
        # not from 0 V. Without a reading nothing is written.
        write = logic.daq.write_analog_output
        written = write.call_count
        self.assertFalse(panel.when_pm_button_clicked(1, "p"))
        self.assertEqual(write.call_count, written)
        self.assertIn("AO1 is not known", panel.status_label.text())
        logic.ao_feedback_cache["AO1"] = 3.0
        panel.ao_step_spinboxes[1].setValue(0.1)
        step = panel.ao_step_spinboxes[1].value()
        self.changes.clear()
        self.assertTrue(panel.when_pm_button_clicked(1, "p"))
        self.expect(f"AO1 changed to {3.0 + step:.6g} V")
        logic.is_initialized = False
        logic.daq = None

    def test_power_meter_wavelength(self):
        panel = self.panel(TLPM)
        logic = panel.logic
        logic.is_connected = True
        logic.hardware = mock.Mock()
        with mock.patch.object(logic, "change_wavelength", return_value=780.0):
            panel.stop_scan()
            self.assertFalse(panel._start_logic_job("do_read_power"))
            panel.set_wavelength()
            self.expect("wavelength changed to 780 nm")
        logic.is_connected = False

    def test_modulator_and_monochromator(self):
        for panel_type in (PEM100, SP150):
            with self.subTest(panel=panel_type.__name__):
                hardware = mock.Mock()
                panel = self.panel(panel_type, hardware)
                logic = panel.logic
                hardware.set_wavelength.return_value = 633.0
                hardware.validate_wavelength.side_effect = float
                hardware.read_wavelength.return_value = 633.0
                logic.upward_settle_s = 0.0
                self.assertTrue(panel.stop_scan())
                self.assertTrue(logic.submit_ui_job(logic.set_wavelength, 633.0))
                self.expect("wavelength changed to 633")
                self.assertFalse(logic.submit_ui_job(logic.get_wavelength))
                panel.force_stop()
                # A stop of the scan stays in force: a click does not clear it.
                logic.submit_ui_job(logic.set_wavelength, 500.0)
                self.expect_nothing(panel)
                self.assertTrue(panel.start_scan())

    def test_camera_settings_but_not_the_read_mode(self):
        panel = self.panel(Andor)
        logic = panel.logic
        with mock.patch.object(logic, "setup_exposure_time"), mock.patch.object(
            logic, "setup_read_mode"
        ) as read_mode:
            panel.stop_scan()
            logic.setpoint_exposure_time = 0.5
            self.assertTrue(panel._start_logic_job("setup_exposure_time"))
            self.expect("exposure time changed to 0.5 s")
            panel._start_logic_job("setup_read_mode")
            self.expect_nothing(panel)
            read_mode.assert_not_called()
            panel.start_scan()


class TurnTakingTests(unittest.TestCase):
    def test_exchanges_of_a_lock_in_do_not_mix(self):
        """Every query of one thread is followed by its own answer."""
        open_queries = []
        mixed = []

        class Instrument:
            def write(self, command):
                self.query(command)

            def query(self, command):
                open_queries.append(command)
                time.sleep(0.001)
                if len(open_queries) > 1:
                    mixed.append(tuple(open_queries))
                open_queries.remove(command)
                return "1"

        hardware = SR830_Hardware(None, mock.Mock())
        hardware._vi = Instrument()

        def scan():
            for _ in range(50):
                hardware.get_X()

        scanning = threading.Thread(target=scan)
        scanning.start()
        while scanning.is_alive():
            hardware.set_sensitivity(5)
        scanning.join()
        self.assertEqual(mixed, [])

    def test_a_stop_ends_the_ramp_and_the_one_waiting_for_it(self):
        logic = Keithley24xxLogic(mock.Mock())
        hardware = mock.Mock()
        hardware.io_lock = threading.RLock()
        hardware.read.return_value = "0.0"
        logic.k24xxHardware = hardware
        logic.sour = "volt"
        logic.sens = "curr"
        logic.ramp_rate = 0.1
        ramps = [threading.Thread(target=logic.ramp_voltage_to, args=(value,)) for value in (5.0, -5.0)]
        ramps[0].start()
        self.assertTrue(wait_for(lambda: hardware.set_sour_volt_to.call_count > 2))
        ramps[1].start()
        time.sleep(0.05)
        logic.request_force_stop()
        for ramp in ramps:
            ramp.join(5)
            self.assertFalse(ramp.is_alive())
        written = [call.args[0] for call in hardware.set_sour_volt_to.call_args_list]
        self.assertTrue(all(0 <= value < 1 for value in written), written)

        # The next ramp runs again.
        logic.ramp_rate = 1000.0
        logic.ramp_voltage_to(0.01)
        self.assertAlmostEqual(hardware.set_sour_volt_to.call_args.args[0], 0.01)


class _Panel(QtCore.QObject):
    panel_changed = QtCore.pyqtSignal(str)


class ScanLogTests(unittest.TestCase):
    def test_changes_are_logged_with_the_point_while_the_scan_runs(self):
        panel = _Panel()
        log = []
        scan = SimpleNamespace(
            main_window=SimpleNamespace(equips={"sr860_0": panel, "old": object()}),
            logic=SimpleNamespace(completed_points=12),
            info={},
            _followed_panels=[],
            _log_info=log.append,
            _show_waiting_catalog=lambda: None,
        )
        scan._follow_panel_changes = lambda follow: Scan._follow_panel_changes(scan, follow)
        scan._log_panel_change = lambda *args: Scan._log_panel_change(scan, *args)
        for state in ("preparing", "running", "finalizing", "idle"):
            Scan._set_scan_state(scan, state)
            panel.panel_changed.emit(f"sensitivity changed to 1 mV while {state}")
        self.assertEqual(log, ["sr860_0 sensitivity changed to 1 mV while running at point 12"])


if __name__ == "__main__":
    unittest.main()
