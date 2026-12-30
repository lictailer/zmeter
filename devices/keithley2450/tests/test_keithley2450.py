"""keithley2450 against a fake 2450 behind a fake VISA manager, through the
real ``VisaRuntime`` and ``Runner``. No hardware.

Run with:
    python -B -m unittest discover -s devices/keithley2450/tests -p "test_*.py" -v
"""

from __future__ import annotations

import json
import tempfile
import time
import unittest
from pathlib import Path

from devices.keithley2450.driver import READ_COMMAND, Keithley2450Driver, Keithley2450Error
from devices.keithley2450.keithley2450 import DEFAULT_SETTINGS, Keithley2450
from zcore.results import Status
from zcore.runner import DeviceState, Runner

from devices.keithley2450.tests.fake_2450 import Fake2450, fake_visa

ADDRESS = "GPIB0::18::INSTR"
WAIT_S = 10.0

OUTPUT_COMMANDS = (":OUTP", "*RST", ":SYST:PRES", "*RCL")
RANGE_OR_LIMIT_WRITES = ("RANG", "ILIM ", "VLIM ", ":PROT")


def writes(commands):
    """Commands that can change a setting (not queries, not device clear)."""
    return [
        c for c in commands
        if c != "<device clear>" and not c.rstrip().endswith("?") and "?" not in c.split(" ")[0]
    ]


class DeviceCase(unittest.TestCase):
    """A connected device on a fake instrument, settings in a temp folder."""

    instrument_kwargs = {}

    def setUp(self):
        self.instrument = Fake2450(**self.instrument_kwargs)
        self.visa = fake_visa({ADDRESS: self.instrument})
        self.addCleanup(self.visa.shutdown)
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.settings_path = Path(folder.name) / "config" / "keithley2450.json"
        self.device = Keithley2450(runtime={"visa": self.visa})
        self.device.settings_path = self.settings_path
        self.runner = Runner(self.device, name="keithley2450_0")
        self.addCleanup(self.runner.shutdown, WAIT_S)

    def connect(self):
        result = self.runner.connect(ADDRESS, source="test")
        self.assertTrue(result.ok, result.reason)
        self.instrument.clear_log()


class DeclarationTests(unittest.TestCase):
    def test_scan_channels(self):
        spec = Keithley2450.spec()
        self.assertEqual(spec.controls, ("source_voltage", "source_current"))
        self.assertEqual(spec.readouts, ("source_voltage", "source_current", "voltage", "current"))
        self.assertEqual(spec.runtime_services, ("visa",))
        self.assertTrue(spec.has_stop_hardware)

    def test_sources_ramp_at_20_hz_with_named_rate_and_threshold(self):
        parameters = Keithley2450.spec().parameters
        for name, prefix in (("source_voltage", "voltage"), ("source_current", "current")):
            ramp = parameters[name].ramp
            self.assertEqual(ramp.interval, 0.05)
            self.assertEqual(ramp.rate, f"{prefix}_ramp_rate")
            self.assertEqual(ramp.threshold, f"{prefix}_ramp_threshold")
        self.assertEqual(DEFAULT_SETTINGS["voltage_ramp_rate"], 1.0)
        self.assertEqual(DEFAULT_SETTINGS["voltage_ramp_threshold"], 0.5)

    def test_no_safe_values(self):
        for name, parameter in Keithley2450.spec().parameters.items():
            self.assertIsNone(parameter.safe, name)


class ConnectTests(DeviceCase):
    def test_a_set_up_instrument_with_the_output_on_gets_no_write(self):
        self.instrument.output = True
        self.instrument.levels["VOLT"] = 1.5
        result = self.runner.connect(ADDRESS, source="test")
        self.assertTrue(result.ok, result.reason)
        sent = self.instrument.commands()
        self.assertEqual(writes(sent), [])
        self.assertTrue(self.instrument.output)
        self.assertEqual(self.instrument.levels["VOLT"], 1.5)
        self.assertIn("*LANG?", sent)
        self.assertEqual(self.runner.get("source_voltage", source="panel").value, 1.5)
        self.assertEqual(self.runner.get("source_mode", source="panel").value, "VOLT")

    def test_connect_initializes_what_differs_and_turns_the_output_on_last(self):
        fake = self.instrument
        fake.output = False
        fake.levels["VOLT"] = 0.3
        fake.ilim, fake.vlim = 1e-5, 200.0
        fake.delay_auto["VOLT"] = False
        fake.readback["CURR"] = False
        fake.backlight = "OFF"
        fake.current_range, fake.current_range_auto = 1e-7, True
        result = self.runner.connect(ADDRESS, source="test")
        self.assertTrue(result.ok, result.reason)
        self.assertEqual(
            writes(fake.commands()),
            [":SOUR:VOLT:ILIM 1e-07", ":SOUR:CURR:VLIM 21", ":SOUR:VOLT:DEL:AUTO ON",
             ":SOUR:CURR:READ:BACK ON", ":DISP:LIGH:STAT ON50",
             ":SENS:CURR:RANG:AUTO OFF", ":SENS:CURR:RANG 1e-06", ":OUTP ON"],
        )
        self.assertTrue(fake.output)
        self.assertEqual((fake.ilim, fake.vlim), (1e-7, 21.0))
        self.assertEqual((fake.current_range, fake.current_range_auto), (1e-6, False))
        self.assertEqual(fake.levels["VOLT"], 0.3)  # the level is not changed

    def test_fixed_100_na_range_is_changed_to_1_ua(self):
        self.instrument.output = True
        self.instrument.current_range = 1e-7
        self.assertTrue(self.runner.connect(ADDRESS, source="test").ok)
        self.assertEqual(writes(self.instrument.commands()), [":SENS:CURR:RANG 1e-06"])

    def test_connect_writes_no_other_range_and_no_reset(self):
        fake = self.instrument
        fake.output = False
        fake.ilim = 1e-3
        fake.current_range_auto = True
        self.assertTrue(self.runner.connect(ADDRESS, source="test").ok)
        for command in writes(fake.commands()):
            if "RANG" in command:
                self.assertTrue(command.startswith(":SENS:CURR:RANG"), command)
            self.assertFalse(command.startswith(("*RST", ":SYST:PRES", "*RCL")), command)

    def test_connect_matches_the_measure_function(self):
        self.instrument.output = True
        self.instrument.sense_function = "VOLT"
        self.assertTrue(self.runner.connect(ADDRESS, source="test").ok)
        self.assertEqual(writes(self.instrument.commands()), [':SENS:FUNC "CURR"'])

    def test_disconnect_sends_nothing(self):
        self.instrument.output = True
        self.connect()
        self.assertTrue(self.runner.disconnect(source="test").ok)
        self.assertEqual(self.instrument.commands(), [])
        self.assertTrue(self.instrument.output)
        self.assertTrue(self.instrument.closed)

    def test_shutdown_sends_nothing(self):
        self.instrument.output = True
        self.connect()
        self.assertTrue(self.runner.shutdown(WAIT_S))
        self.assertEqual(writes(self.instrument.commands()), [])
        self.assertTrue(self.instrument.output)


class InterruptedSessionTests(DeviceCase):
    """A query cut off by a disconnect left a reply in the instrument."""

    def test_connect_clears_the_device_first(self):
        self.instrument.output = True
        self.instrument.stale_reply = "1.0E+00,2.0E-09"
        result = self.runner.connect(ADDRESS, source="test")
        self.assertTrue(result.ok, result.reason)
        self.assertEqual(self.instrument.commands()[0], "<device clear>")
        self.assertTrue(self.instrument.output)


class WrongCommandSetTests(DeviceCase):
    instrument_kwargs = {"language": "SCPI2400"}

    def test_refused_with_the_front_panel_hint(self):
        result = self.runner.connect(ADDRESS, source="test")
        self.assertEqual(result.status, Status.FAILED)
        self.assertIn("Command Set", result.reason)
        self.assertEqual(self.runner.state, DeviceState.ERROR)
        self.assertEqual(writes(self.instrument.commands()), [])


class NoLangAnswerTests(DeviceCase):
    instrument_kwargs = {"language": None}

    def test_refused_with_the_front_panel_hint(self):
        result = self.runner.connect(ADDRESS, source="test")
        self.assertEqual(result.status, Status.FAILED)
        self.assertIn("Command Set", result.reason)


class WrongInstrumentTests(DeviceCase):
    instrument_kwargs = {"idn": "KEITHLEY INSTRUMENTS,MODEL 2460,1,1"}

    def test_refused(self):
        result = self.runner.connect(ADDRESS, source="test")
        self.assertEqual(result.status, Status.FAILED)
        self.assertIn("not a 2450", result.reason)
        self.assertNotIn("*LANG?", self.instrument.commands())


class EmulatingA2400Tests(DeviceCase):
    """A 2450 in 2400 emulation answers *IDN? like a 2400."""

    instrument_kwargs = {"idn": "KEITHLEY INSTRUMENTS INC.,MODEL 2400,1,1", "language": None}

    def test_refused_with_the_front_panel_hint(self):
        result = self.runner.connect(ADDRESS, source="test")
        self.assertEqual(result.status, Status.FAILED)
        self.assertIn("Command Set", result.reason)
        self.assertEqual(writes(self.instrument.commands()), [])

    def test_query_timeout_is_shorter_than_the_connect(self):
        self.runner.connect(ADDRESS, source="test")
        self.assertLessEqual(self.instrument.timeout, 2000)


class RampTests(DeviceCase):
    def setUp(self):
        super().setUp()
        self.connect()

    def level_writes(self, prefix=":SOUR:VOLT "):
        return [c for c in self.instrument.commands() if c.startswith(prefix)]

    def test_small_step_is_one_write_after_reading_the_start(self):
        result = self.runner.set("source_voltage", 0.02, source="scan")
        self.assertTrue(result.ok, result.reason)
        sent = self.instrument.commands()
        self.assertEqual(sent[:2], [":SOUR:FUNC?", ":SOUR:VOLT?"])
        self.assertEqual(self.level_writes(), [":SOUR:VOLT 0.02"])
        self.assertNotIn(READ_COMMAND, sent)

    def test_large_move_ramps_at_the_rate_in_20_hz_steps(self):
        start = time.monotonic()
        result = self.runner.set("source_voltage", 2.0, source="panel")
        elapsed = time.monotonic() - start
        self.assertTrue(result.ok, result.reason)
        values = [float(c.split()[1]) for c in self.level_writes()]
        self.assertEqual(len(values), 40)  # 0.05 V per step at 1 V/s
        for index, value in enumerate(values, 1):
            self.assertAlmostEqual(value, 0.05 * index)
        self.assertGreater(elapsed, 1.9)

    def test_half_volt_move_is_one_write(self):
        self.assertTrue(self.runner.set("source_voltage", 0.5, source="scan").ok)
        self.assertEqual(self.level_writes(), [":SOUR:VOLT 0.5"])

    def test_ramp_starts_from_the_front_panel_value(self):
        self.instrument.front_panel(voltage=2.0)
        self.assertTrue(self.runner.set("source_voltage", 1.9, source="scan").ok)
        self.assertEqual(self.level_writes(), [":SOUR:VOLT 1.9"])

    def test_threshold_and_rate_are_panel_settings_saved_per_address(self):
        self.assertTrue(self.runner.set("voltage_ramp_threshold", 0.0, source="panel").ok)
        self.assertTrue(self.runner.set("voltage_ramp_rate", 0.5, source="panel").ok)
        saved = json.loads(self.settings_path.read_text(encoding="utf-8"))
        self.assertEqual(saved[ADDRESS]["voltage_ramp_threshold"], 0.0)
        self.assertEqual(saved[ADDRESS]["voltage_ramp_rate"], 0.5)
        self.instrument.clear_log()
        self.assertTrue(self.runner.set("source_voltage", 0.1, source="panel").ok)
        self.assertEqual(len(self.level_writes()), 4)  # 0.025 V per step at 0.5 V/s

    def test_saved_settings_are_loaded_at_connect(self):
        self.assertTrue(self.runner.set("voltage_ramp_rate", 2.5, source="panel").ok)
        self.assertTrue(self.runner.disconnect(source="test").ok)
        self.device.settings = dict(DEFAULT_SETTINGS)
        self.connect()
        self.assertEqual(self.runner.get("voltage_ramp_rate", source="panel").value, 2.5)

    def test_current_limit_and_range_are_saved_and_set_before_the_output_turns_on(self):
        self.assertTrue(self.runner.set("current_range", 1e-5, source="panel").ok)
        self.assertTrue(self.runner.set("current_limit", 2e-6, source="panel").ok)
        self.assertEqual((self.instrument.ilim, self.instrument.current_range), (2e-6, 1e-5))
        self.assertTrue(self.runner.disconnect(source="test").ok)
        self.instrument.front_panel(output=False)
        self.instrument.ilim, self.instrument.current_range = 1e-3, 1e-7
        self.instrument.clear_log()
        self.assertTrue(self.runner.connect(ADDRESS, source="test").ok)
        self.assertEqual(
            writes(self.instrument.commands()),
            [":SOUR:VOLT:ILIM 2e-06", ":SENS:CURR:RANG 1e-05", ":OUTP ON"],
        )
        self.assertEqual(self.runner.get("current_range", source="panel").value, 1e-5)

    def test_a_limit_the_instrument_does_not_take_is_reported_and_not_saved(self):
        self.instrument.ignored = (":SOUR:VOLT:ILIM",)
        result = self.runner.set("current_limit", 5e-9, source="panel")
        self.assertEqual(result.status, Status.FAILED)
        self.assertIn("did not take the current limit 5e-09 A, it has 1.000000E-07 A", result.reason)
        self.assertFalse(self.settings_path.exists())

    def test_source_current_is_refused_while_sourcing_voltage(self):
        result = self.runner.set("source_current", 1e-9, source="scan")
        self.assertEqual(result.status, Status.FAILED)
        self.assertIn("change source_mode on the panel", result.reason)
        self.assertEqual(self.level_writes(":SOUR:CURR "), [])

    def test_front_panel_mode_change_is_seen_before_the_first_step(self):
        self.instrument.front_panel(source_function="CURR")
        result = self.runner.set("source_voltage", 0.1, source="scan")
        self.assertEqual(result.status, Status.FAILED)
        self.assertEqual(self.level_writes(), [])

    def test_out_of_instrument_range_is_refused(self):
        result = self.runner.set("source_voltage", 250.0, source="scan")
        self.assertEqual(result.status, Status.FAILED)
        self.assertIn("limit", result.reason)


class ModeAndReadTests(DeviceCase):
    def setUp(self):
        super().setUp()
        self.connect()

    def test_one_read_gives_voltage_and_current(self):
        self.instrument.output = True
        self.instrument.levels["VOLT"] = 2.0
        voltage = self.runner.get("voltage", source="scan")
        current = self.runner.get("current", source="scan")
        self.assertAlmostEqual(voltage.value, 2.0)
        self.assertAlmostEqual(current.value, 2e-6)
        self.assertEqual(self.instrument.commands().count(READ_COMMAND), 1)

    def test_mode_change_keeps_the_output_and_ranges(self):
        self.instrument.output = True
        result = self.runner.set("source_mode", "CURR", source="panel")
        self.assertTrue(result.ok, result.reason)
        self.assertEqual(writes(self.instrument.commands()), [":SOUR:FUNC CURR", ':SENS:FUNC "VOLT"'])
        self.assertTrue(self.instrument.output)
        self.instrument.levels["CURR"] = 1e-6
        self.instrument.clear_log()
        self.assertAlmostEqual(self.runner.get("voltage", source="scan").value, 1.0)
        self.assertAlmostEqual(self.runner.get("current", source="scan").value, 1e-6)
        result = self.runner.set("source_voltage", 0.1, source="scan")
        self.assertEqual(result.status, Status.FAILED)
        self.assertTrue(self.runner.set("source_current", 1.1e-6, source="scan").ok)
        self.assertEqual(writes(self.instrument.commands()), [":SOUR:CURR 1.1e-06"])

    def test_output_only_from_the_panel(self):
        self.assertTrue(self.runner.set("output", True, source="panel").ok)
        self.assertEqual(writes(self.instrument.commands()), [":OUTP ON"])
        self.assertNotIn("output", Keithley2450.spec().controls)

    def test_nplc_sets_both_functions(self):
        self.assertTrue(self.runner.set("nplc", 0.1, source="panel").ok)
        self.assertEqual(self.instrument.nplc, {"CURR": 0.1, "VOLT": 0.1})
        self.assertEqual(self.runner.get("nplc", source="panel").value, 0.1)

    def test_panel_rows_are_source_measurement_settings(self):
        spec = Keithley2450.spec()
        self.assertEqual(spec.multis["measurement"].group, "Measurement")
        groups = {name: p.group for name, p in spec.parameters.items()}
        self.assertEqual(set(groups.values()), {"Source", "Settings"})
        self.assertEqual(
            [n for n, g in groups.items() if g == "Settings"],
            ["nplc", "current_limit", "current_range", "voltage_ramp_rate", "voltage_ramp_threshold", "current_ramp_rate",
             "current_ramp_threshold"],
        )

    def test_no_range_limit_or_output_write_in_a_scan(self):
        self.instrument.output = True
        for value in (0.02, 0.04, 0.06, 0.04, 0.02):
            self.assertTrue(self.runner.set("source_voltage", value, source="scan").ok)
            self.runner.get("voltage", source="scan")
            self.runner.get("current", source="scan")
        sent = writes(self.instrument.commands())
        self.assertEqual(len(sent), 5)
        for command in sent:
            self.assertFalse(any(word in command for word in RANGE_OR_LIMIT_WRITES), command)
            self.assertFalse(command.startswith(OUTPUT_COMMANDS), command)
        # Per point: :SOUR:FUNC?, :SOUR:VOLT?, one write, one READ?.
        self.assertEqual(len(self.instrument.commands()), 5 * 4)


class DriverTests(unittest.TestCase):
    def test_without_a_visa_runtime_connect_fails(self):
        with self.assertRaises(Keithley2450Error):
            Keithley2450Driver().connect(ADDRESS, 1.0)


if __name__ == "__main__":
    unittest.main()
