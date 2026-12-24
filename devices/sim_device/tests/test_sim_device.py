"""sim_device without Qt: the declaration, the driver and the device behind a
real ``Runner``. Simulated instrument only; no hardware.

Run with:
    python -B -m unittest discover -s devices/sim_device/tests -p "test_*.py" -v
"""

from __future__ import annotations

import threading
import time
import unittest

from devices.sim_device.driver import ROOM_TEMPERATURE_K, TEMPERATURE_TAU_S, SimDriver
from devices.sim_device.sim_device import SimDevice
from devices.sim_device.simulator import MockDeviceConnectionError, MockDeviceSimulator
from zcore.events import Progress
from zcore.results import Status
from zcore.runner import DeviceState, Runner

WAIT_S = 5.0
SEED = 12345


class FakeClock:
    def __init__(self):
        self.now = 100.0

    def __call__(self):
        return self.now


class DeclarationTests(unittest.TestCase):
    def test_scan_channels(self):
        spec = SimDevice.spec()
        self.assertEqual(
            spec.readouts,
            ("channel_A", "channel_B", "ramp_channel_A", "ramp_channel_B", "random_channel",
             "X", "Y", "temperature"),
        )
        self.assertEqual(spec.controls, ("channel_A", "channel_B", "ramp_channel_A", "ramp_channel_B"))
        self.assertEqual(tuple(spec.arrays), ("spectrum", "frame"))
        self.assertEqual(spec.snapshot, ("gain", "temperature"))
        self.assertEqual(spec.standard_actions, ("reset",))
        self.assertTrue(spec.has_stop_hardware)

    def test_every_sdk_feature_the_plan_names_is_declared(self):
        parameters = SimDevice.spec().parameters
        self.assertIsNotNone(parameters["ramp_channel_A"].ramp)
        self.assertIsNotNone(parameters["temperature"].stable)
        self.assertEqual(parameters["temperature"].poll, 1.0)
        self.assertIs(parameters["output_enabled"].safe, False)
        self.assertEqual(parameters["gain"].dtype.values, (1, 10, 100))
        self.assertTrue(parameters["offset"].limits.reason)
        self.assertEqual(SimDevice.spec().multis["outputs"].components, ("X", "Y"))
        for name in ("channel_A", "channel_B", "ramp_channel_A", "ramp_channel_B"):
            self.assertEqual(parameters[name].limits, (-10.0, 10.0))


class DriverTests(unittest.TestCase):
    def setUp(self):
        self.clock = FakeClock()
        self.driver = SimDriver(clock=self.clock)
        self.driver.connect("SIM::TEST", 1.0)
        self.addCleanup(self.driver.disconnect)

    def test_same_seed_reads_the_same_values_as_the_shared_simulator(self):
        reference = MockDeviceSimulator(SEED)
        reference.connect("REF")
        for value in (0.5, -1.25, 3.0):
            self.driver.set_channel_A(value)
            reference.set_channel("A", value)
            self.assertEqual(self.driver.read_channel_A(), reference.read_channel("A"))
            self.assertEqual(self.driver.read_random_channel(), reference.read_random_channel())
            self.assertEqual(self.driver.read_spectrum(), reference.read_spectrum())
            self.assertEqual(self.driver.read_frame(), reference.read_frame())

    def test_setpoint_and_extras_draw_no_random_numbers(self):
        reference = MockDeviceSimulator(SEED)
        reference.connect("REF")
        self.driver.set_channel_A(1.0)
        reference.set_channel("A", 1.0)
        self.driver.set_output_enabled(True)
        for _ in range(3):
            self.assertEqual(self.driver.setpoint_A(), 1.0)
            self.driver.read_xy()
            self.driver.read_temperature()
            self.driver.get_fail_after()
        self.assertEqual(self.driver.read_channel_A(), reference.read_channel("A"))

    def test_reseed_restarts_the_random_sequence(self):
        first = self.driver.read_random_channel()
        self.driver.read_random_channel()
        self.driver.simulator.reseed(SEED)
        self.assertEqual(self.driver.read_random_channel(), first)

    def test_array_shapes_and_axis(self):
        self.assertEqual(self.driver.spectrum_shape(), (64,))
        (axis,) = self.driver.spectrum_axis()
        self.assertEqual((axis[0], axis[-1], len(axis)), (500.0, 531.5, 64))
        self.assertEqual(self.driver.frame_shape(), (8, 12))

    def test_xy_follows_gain_offset_and_output(self):
        self.driver.set_channel_A(0.5)
        self.driver.set_channel_B(-0.25)
        self.assertEqual(self.driver.read_xy(), (0.0, 0.0))
        self.driver.set_output_enabled(True)
        self.driver.set_gain(10)
        self.driver.set_offset(1.0)
        self.assertEqual(self.driver.read_xy(), (6.0, -2.5))

    def test_temperature_approaches_the_setpoint(self):
        self.assertEqual(self.driver.read_temperature(), ROOM_TEMPERATURE_K)
        self.driver.set_temperature_setpoint(10.0)
        self.clock.now += TEMPERATURE_TAU_S
        expected = 10.0 + (ROOM_TEMPERATURE_K - 10.0) * 0.36787944117144233
        self.assertAlmostEqual(self.driver.read_temperature(), expected, places=9)
        self.clock.now += 30 * TEMPERATURE_TAU_S
        self.assertAlmostEqual(self.driver.read_temperature(), 10.0, places=6)

    def test_fault_parameters(self):
        self.driver.set_fail_after(2)
        self.assertEqual(self.driver.get_fail_after(), 2)
        self.driver.read_channel_A()
        with self.assertRaises(RuntimeError):
            self.driver.read_channel_A()
        self.assertEqual(self.driver.get_fail_after(), 0)
        self.driver.set_random_failure(0.25)
        self.assertEqual(self.driver.get_random_failure(), 0.25)
        self.driver.set_random_failure(0.0)
        self.assertEqual(self.driver.get_random_failure(), 0.0)

    def test_reset_restores_defaults(self):
        self.driver.set_channel_A(2.0)
        self.driver.set_gain(100)
        self.driver.set_output_enabled(True)
        self.driver.set_fail_after(5)
        self.driver.reset()
        self.assertEqual(self.driver.setpoint_A(), 0.0)
        self.assertEqual((self.driver.get_gain(), self.driver.get_output_enabled()), (1, False))
        self.assertEqual(self.driver.get_fail_after(), 0)

    def test_writes_need_a_connection(self):
        self.driver.disconnect()
        for call in (
            lambda: self.driver.set_channel_A(1.0),
            lambda: self.driver.setpoint_A(),
            lambda: self.driver.set_gain(10),
            lambda: self.driver.read_temperature(),
        ):
            with self.assertRaises(MockDeviceConnectionError):
                call()


class RunnerTests(unittest.TestCase):
    """SimDevice behind the real Runner (worker and watchdog threads)."""

    def setUp(self):
        self.driver = SimDriver()
        self.runner = Runner(SimDevice(driver=self.driver), name="sim_device_0")
        self.addCleanup(self.runner.shutdown, WAIT_S)
        self.assertTrue(self.runner.connect("SIM::TEST", source="test").ok)

    def channel_writes(self):
        """The channel writes the simulated instrument received so far."""
        return [line for line in self.driver.command_log if "SET_CHANNEL_" in line]

    def channel_values(self):
        """The simulator's stored channel values; readable while disconnected."""
        return {name: round(value, 9) for name, value in self.driver.simulator._channel_values.items()}

    def test_connect_reads_every_parameter_once(self):
        self.assertEqual(self.runner.state, DeviceState.IDLE)
        log = "\n".join(self.driver.command_log)
        self.assertEqual(log.count("GET_CHANNEL_A"), 1)
        self.assertEqual(log.count("GET_RANDOM_CHANNEL"), 1)
        self.assertNotIn("GET_SPECTRUM", log)  # arrays are not read on connect

    def test_scan_channels_read_and_write(self):
        self.assertTrue(self.runner.set("channel_A", 1.5, source="scan").ok)
        self.assertAlmostEqual(self.runner.get("channel_A", source="scan").value, 1.5, delta=0.01)
        result = self.runner.get("spectrum", source="scan")
        self.assertEqual(len(result.value), 64)

    def test_limits_refuse_before_the_simulator(self):
        result = self.runner.set("channel_B", 10.5, source="panel")
        self.assertEqual(result.status, Status.FAILED)
        self.assertIn("limit", result.reason)
        self.assertEqual(self.driver.setpoint_B(), 0.0)

    def test_ramp_reaches_the_target_in_steps(self):
        events = []
        self.runner.bus.subscribe(events.append, Progress)
        result = self.runner.set("ramp_channel_A", 0.5, source="panel")
        self.assertTrue(result.ok, result.reason)
        self.assertEqual(self.driver.setpoint_A(), 0.5)
        steps = [e.value for e in events if e.name == "ramp_channel_A"]
        self.assertGreaterEqual(len(steps), 5)
        previous = 0.0
        for value in steps:
            self.assertLessEqual(abs(value - previous), 0.1 + 1e-9)
            previous = value

    def test_cancel_stops_a_ramp_part_way(self):
        done = []
        thread = threading.Thread(
            target=lambda: done.append(self.runner.set("ramp_channel_B", 5.0, source="panel"))
        )
        thread.start()
        deadline = time.monotonic() + WAIT_S
        while self.driver.setpoint_B() < 0.2 and time.monotonic() < deadline:
            time.sleep(0.005)
        self.runner.cancel()
        thread.join(WAIT_S)
        self.assertEqual(done[0].status, Status.CANCELLED)
        self.assertLess(self.driver.setpoint_B(), 5.0)

    def test_force_stop_turns_the_output_off(self):
        self.assertTrue(self.runner.set("output_enabled", True, source="panel").ok)
        report = self.runner.force_stop()
        self.assertTrue(report.quiesced)
        self.assertTrue(report.safe.result(WAIT_S).ok)
        self.assertFalse(self.driver.get_output_enabled())

    def test_disconnect_leaves_the_outputs_untouched(self):
        self.assertTrue(self.runner.set("output_enabled", True, source="panel").ok)
        self.assertTrue(self.runner.set("channel_A", 1.5, source="panel").ok)
        self.assertTrue(self.runner.set("ramp_channel_B", -0.3, source="panel").ok)
        before = self.channel_writes()
        self.assertTrue(self.runner.disconnect(source="panel").ok)
        self.assertFalse(self.driver.connected)
        self.assertTrue(self.driver.get_output_enabled())  # declares safe=False: left on
        self.assertEqual(self.channel_writes(), before)  # nothing written on the way out
        self.assertEqual(self.channel_values(), {"A": 1.5, "B": -0.3})

    def test_shutdown_leaves_the_outputs_untouched(self):
        # Program close ends in Runner.shutdown().
        self.assertTrue(self.runner.set("output_enabled", True, source="panel").ok)
        self.assertTrue(self.runner.set("channel_A", 1.5, source="panel").ok)
        before = self.channel_writes()
        self.assertTrue(self.runner.shutdown(WAIT_S))
        self.assertFalse(self.driver.connected)
        self.assertTrue(self.driver.get_output_enabled())
        self.assertEqual(self.channel_writes(), before)
        self.assertEqual(self.channel_values(), {"A": 1.5, "B": 0.0})

    def test_multi_parameter_components(self):
        self.runner.set("channel_A", 0.5, source="panel")
        self.runner.set("output_enabled", True, source="panel")
        self.runner.set("gain", 10, source="panel")
        self.assertEqual(self.runner.get("X", source="scan").value, 5.0)
        self.assertEqual(self.runner.get("Y", source="scan").value, 0.0)

    def test_fail_after_gives_a_failed_result(self):
        self.assertTrue(self.runner.set("fail_after", 1, source="panel").ok)
        result = self.runner.get("channel_A", source="scan")
        self.assertEqual(result.status, Status.FAILED)
        self.assertIn("fail-after", result.reason)

    def test_wait_stable_on_the_temperature(self):
        self.assertTrue(self.runner.set("temperature_setpoint", 295.02, source="panel").ok)
        result = self.runner.wait_stable("temperature", source="panel", timeout=WAIT_S)
        self.assertTrue(result.ok, result.reason)
        self.assertAlmostEqual(result.value, 295.02, delta=0.05)

    def test_reset_action(self):
        self.runner.set("channel_A", 2.0, source="panel")
        self.assertTrue(self.runner.call("reset", source="panel").ok)
        self.assertEqual(self.driver.setpoint_A(), 0.0)


class IdentityTests(unittest.TestCase):
    """identify() and the two address fault switches (ADR 005)."""

    def make_runner(self):
        driver = SimDriver()
        runner = Runner(SimDevice(driver=driver), name="sim_device_0")
        self.addCleanup(runner.shutdown, WAIT_S)
        return runner, driver

    def test_declaration(self):
        spec = SimDevice.spec()
        self.assertEqual((spec.identify, spec.identity_contains), ("idn", "SimDevice"))

    def test_connect_reports_the_identity(self):
        runner, _driver = self.make_runner()
        self.assertTrue(runner.connect("SIM::INSTR", source="test").is_ok)
        self.assertEqual(runner.identity, "ZMeter,SimDevice,SIM::INSTR,1.0")
        self.assertTrue(runner.disconnect(source="test").is_ok)
        self.assertEqual(runner.identity, "")

    def test_wrong_identity_switch_refuses_the_connect_before_any_read(self):
        runner, driver = self.make_runner()
        result = runner.connect("SIM::WRONG::INSTR", source="test")
        self.assertIs(result.status, Status.FAILED)
        self.assertTrue(result.reason.startswith("wrong instrument"), result.reason)
        self.assertIn("KEITHLEY", result.reason)
        self.assertFalse(driver.connected)
        # Only connect and disconnect reached the simulator: nothing was read.
        self.assertEqual([line.split()[2] for line in driver.command_log], ["CONNECT", "DISCONNECT"])
        self.assertEqual(runner.state, DeviceState.ERROR)
        # Connect anyway connects that device once.
        self.assertTrue(runner.connect("SIM::WRONG::INSTR", source="test", accept_identity=True).is_ok)
        self.assertIn("KEITHLEY", runner.identity)

    def test_no_reply_switch_fails_the_connect(self):
        runner, driver = self.make_runner()
        result = runner.connect("SIM::NOREPLY", source="test")
        self.assertIs(result.status, Status.FAILED)
        self.assertIn("TimeoutError", result.reason)
        self.assertFalse(driver.connected)


if __name__ == "__main__":
    unittest.main()
