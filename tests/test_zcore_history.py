"""History, the last value ZMeter set on a control channel (phase 2 U2): the
Runner keeps it, and the artificial channel and Shift Compensation use it as a
readback. Fake devices, no Qt, no hardware."""

import io
import math
import random
import threading
import unittest
from contextlib import redirect_stdout

import numpy as np

from core.scan_logic import ScanLogic
from tests.fake_channel_host import FakeDevice
from tests.gate_devices import Gate, GateDriver, GateLab
from zcore.channels.providers import HISTORY, HistoryUnknownError
from zcore.channels.results import WriteSource
from zcore.channels.shift_compensation.persistence import mappings_from_set_payload
from zcore.runner import Operation, Runner, Source


class RunnerHistoryTests(unittest.TestCase):
    def setUp(self):
        self.device = Gate(GateDriver())
        self.driver = self.device.driver
        self.driver.level = 0.7
        self.runner = Runner(self.device, name="gate")
        self.addCleanup(self.runner.shutdown)

    def connect(self):
        self.assertTrue(self.runner.connect("FAKE::1", source=Source.TEST).is_ok)
        self.driver.reads = 0

    def history(self, name="V"):
        return self.runner.history(name, source=Source.SCAN)

    def test_every_source_writes_it_and_no_reading_is_made(self):
        self.connect()
        for value, source in enumerate((Source.SCAN, Source.QUEUE, Source.PANEL, Source.ROUTER), 1):
            self.runner.set("plain", float(value), source=source)
            self.assertEqual(self.history("plain").value, float(value))
        self.assertEqual(self.driver.reads, 0)

    def test_without_a_write_the_channel_is_read_once(self):
        self.connect()
        self.driver.noise = [0.01, 0.02]
        self.assertAlmostEqual(self.history("plain").value, 0.71)
        self.assertAlmostEqual(self.history("plain").value, 0.71)
        self.assertEqual(self.driver.reads, 1)

    def test_a_fresh_history_asks_the_instrument_and_is_kept(self):
        self.connect()
        self.runner.set("plain", 0.2, source=Source.PANEL)
        self.driver.level = 0.9  # on the front panel
        self.assertEqual(self.history("plain").value, 0.2)
        fresh = self.runner.history("plain", source=Source.PANEL, fresh=True)
        self.assertEqual((fresh.value, self.driver.reads), (0.9, 1))
        self.assertEqual((self.history("plain").value, self.driver.reads), (0.9, 1))
        # A channel that cannot be read keeps the value set last.
        self.runner.set("offset", 0.5, source=Source.PANEL)
        self.assertEqual(self.runner.history("offset", source=Source.PANEL, fresh=True).value, 0.5)

    def test_a_channel_without_get_is_unknown_until_it_is_set(self):
        self.connect()
        result = self.history("offset")
        self.assertFalse(result.is_ok)
        self.assertIn("cannot be read", result.reason)
        self.assertIsNone(self.runner.known_history("offset"))
        self.runner.set("offset", 0.5, source=Source.SCAN)
        self.assertEqual(self.history("offset").value, 0.5)

    def test_a_stopped_ramp_leaves_the_last_step(self):
        self.connect()
        self.driver.rate = 1.0
        stepped = threading.Event()
        self.driver.on_write = lambda _value: len(self.driver.writes) >= 3 and stepped.set()
        future = self.runner.submit(Operation.set("V", 5.0, source=Source.SCAN))
        self.assertTrue(stepped.wait(5))
        self.runner.halt()
        self.assertFalse(future.result(5).is_ok)
        self.assertEqual(self.history().value, self.driver.level)
        self.assertLess(self.driver.level, 5.0)

    def test_a_connect_clears_it(self):
        self.connect()
        self.runner.set("V", 1.0, source=Source.SCAN)
        self.runner.disconnect(source=Source.TEST)
        self.assertFalse(self.history().is_ok)
        self.driver.level = 0.25  # the front panel, while disconnected
        self.connect()
        self.assertEqual(self.history().value, 0.25)

    def test_a_failed_write_forgets_it(self):
        self.connect()
        self.runner.set("plain", 1.0, source=Source.SCAN)
        self.driver.fail = RuntimeError("no answer")
        self.runner.set("plain", 2.0, source=Source.SCAN)
        self.driver.level = 1.5  # who knows
        self.assertEqual(self.history("plain").value, 1.5)

    def test_only_settable_parameters_have_one(self):
        self.assertTrue(self.runner.has_history("V"))
        self.assertFalse(self.runner.has_history("nothing"))
        self.assertFalse(self.history("nothing").is_ok)


class ServiceHistoryTests(unittest.TestCase):
    def setUp(self):
        self.lab = GateLab(self, old={"daq": FakeDevice(controls=("AO0",), readouts=("AO0", "AI0"))})

    def test_only_declarative_controls_have_one(self):
        catalog = self.lab.channels.catalog
        self.assertEqual(
            catalog.history_channels,
            {f"{gate}_{name}" for gate in ("g1", "g2") for name in ("V", "plain", "offset")},
        )
        self.assertEqual(self.lab.channels.default_readback("g1_V"), HISTORY)
        self.assertEqual(self.lab.channels.default_readback("daq_AO0"), "daq_AO0")
        self.assertEqual(self.lab.channels.default_readback("daq_AO1"), "")
        with self.assertRaises(HistoryUnknownError):
            self.lab.service.history("daq_AO0")

    def test_it_is_not_a_readout_channel(self):
        names = [name for names in self.lab.channels.readout_channels().values() for name in names]
        self.assertNotIn(HISTORY, names)

    def test_a_panel_write_changes_it_and_the_mark(self):
        mark = self.lab.service.output_mark("g1_plain")
        operation = Operation.set("plain", 0.5, source=Source.PANEL)
        self.assertTrue(self.lab.service.panel_write("g1", operation).result(5).is_ok)
        self.assertEqual(self.lab.service.history("g1_plain"), 0.5)
        self.assertNotEqual(self.lab.service.output_mark("g1_plain"), mark)


class ArtificialReadbackTests(unittest.TestCase):
    """The artificial channel over two gates (n = V1 + V2, E = V1 - V2)."""

    def setUp(self):
        self.lab = GateLab(self, channel="plain", limits=(-2.0, 2.0))
        self.lab.pair.RAMP_INTER_STEP_DELAY_S = 0.0
        self.quiet = redirect_stdout(io.StringIO())
        self.quiet.__enter__()
        self.addCleanup(self.quiet.__exit__, None, None, None)

    def test_set_config_writes_nothing_and_the_next_move_starts_where_the_gates_are(self):
        self.lab.drivers["g1"].level, self.lab.drivers["g2"].level = 0.5, -0.25
        self.lab.configure("g1_plain", "g2_plain", limits=(-2.0, 2.0))
        state = self.lab.pair.read_all_channel_values()
        self.assertEqual((state["n"], state["E"]), (0.25, 0.75))
        self.assertEqual(self.lab.drivers["g1"].writes, [])
        self.assertEqual(self.lab.drivers["g2"].writes, [])

        self.assertTrue(self.lab.write("n", 0.45).written)
        # Never n = E = 0 (0 V on both gates) on the way.
        self.assertGreater(min(self.lab.drivers["g1"].levels), 0.5)
        self.assertLess(max(self.lab.drivers["g2"].levels), -0.14)
        np.testing.assert_allclose(self.lab.levels(), (0.6, -0.15))
        self.assertAlmostEqual(self.lab.read("n"), 0.45)
        self.assertAlmostEqual(self.lab.read("E"), 0.75)

    def test_a_long_sweep_with_a_noisy_readback_leaves_the_other_channel(self):
        noise = random.Random(1)
        self.lab.configure(
            "g1_plain", "g2_plain", limits=(-2.0, 2.0),
            original_channel_x_readback="g1_plain", original_channel_y_readback="g2_plain",
        )
        self.lab.write("n", 0.0)
        self.lab.write("E", 1.0)
        for driver in self.lab.drivers.values():
            driver.noise = [noise.gauss(0.0, 0.01) for _ in range(4000)]
        readings = []
        logic = ScanLogic(channels=self.lab.service)
        logic.initialize_scan_data(
            {
                "levels": {
                    "level0": {
                        "setters": {"setter0": {"channel": "artificial_channel_n"}},
                        "getters": ["artificial_channel_n", "artificial_channel_E"],
                        "setting_array": np.linspace(-1.0, 1.0, 201)[np.newaxis, :],
                        "settle_time": 0.0,
                        "start_wait_time": 0.0,
                        "manual_set_before": [],
                        "manual_set_after": [],
                    }
                }
            }
        )
        logic.scan()
        readings = logic.level_data_arrays[0][1]
        self.assertGreater(np.std(readings), 0.005)  # the data show the noise
        v1, v2 = self.lab.levels()
        self.assertAlmostEqual(v1 - v2, 1.0, places=9)  # the gates do not
        self.assertAlmostEqual(v1 + v2, 1.0, places=9)

    def test_a_gate_moved_elsewhere_is_noticed(self):
        self.lab.write("n", 1.0)
        self.lab.service.write("g1_plain", 0.9, WriteSource.QUEUE)
        self.assertAlmostEqual(self.lab.read("E"), 0.4)
        self.lab.clear()
        self.lab.write("n", 1.6)
        # E is the present one, and the ramp starts at 0.9 V, not at 0.5 V.
        self.assertGreater(min(self.lab.drivers["g1"].levels), 0.9)
        np.testing.assert_allclose(self.lab.levels(), (1.0, 0.6))

    def test_unknown_gates_are_never_zero(self):
        self.lab.configure("g1_offset", "g2_offset", limits=(-1.0, 1.0))
        self.assertTrue(math.isnan(self.lab.read("n")))
        self.assertEqual(self.lab.pair.read_all_channel_values()["n"], "Unknown")
        refused = self.lab.write("n", 0.5)
        self.assertTrue(refused.refused_by_virtual)
        self.assertIn("present value of E is unknown", refused.reason)
        self.assertEqual(self.lab.drivers["g1"].offset, 0.0)
        # A scan point that sets both does not need the present values.
        results = self.lab.service.write_many(
            {"artificial_channel": {"artificial_channel_n": 0.5, "artificial_channel_E": 0.1}},
            scan_point=True,
        )
        self.assertTrue(all(result.written for result in results))
        self.assertAlmostEqual(self.lab.drivers["g1"].offset, 0.3)
        self.assertAlmostEqual(self.lab.drivers["g2"].offset, 0.2)

    def test_the_read_button_finds_gates_set_by_hand_and_the_next_move_starts_there(self):
        self.lab.write("n", 1.0)
        self.lab.drivers["g1"].level, self.lab.drivers["g2"].level = 1.5, -0.5  # front panels
        state = self.lab.pair.read_all_channel_values()
        self.assertEqual((state["n"], state["E"]), (1.0, 2.0))
        self.lab.clear()
        self.lab.write("n", 1.1)
        self.assertGreaterEqual(min(self.lab.drivers["g1"].levels), 1.5)
        np.testing.assert_allclose(self.lab.levels(), (1.55, -0.45))

    def test_reading_with_a_lost_gate_gives_no_target_as_a_reading(self):
        self.lab.write("n", 1.0)
        self.assertAlmostEqual(self.lab.read("n"), 1.0)
        self.lab.runners["g1"].disconnect(source=Source.TEST)
        self.assertTrue(math.isnan(self.lab.read("n")))
        self.assertTrue(math.isnan(self.lab.read("E")))

    def test_the_read_button_does_not_change_the_targets_of_a_running_scan(self):
        self.lab.write("n", 1.0)
        for driver in self.lab.drivers.values():
            driver.level += 0.01  # only a real reading sees it
        self.lab.pair.original_channel_readbacks = {"g1_plain": "g1_plain", "g2_plain": "g2_plain"}
        state = self.lab.pair.read_all_channel_values(adopt=False)
        self.assertAlmostEqual(state["n"], 1.02)
        self.assertEqual(self.lab.pair._commanded_artificial_values["n"], 1.0)
        self.lab.pair.read_all_channel_values()
        self.assertAlmostEqual(self.lab.pair._commanded_artificial_values["n"], 1.02)

    def test_a_gate_found_outside_the_limits_can_be_brought_back(self):
        self.lab.drivers["g1"].level = 3.0
        self.lab.configure("g1_plain", "g2_plain", limits=(-2.0, 2.0))
        result = self.lab.service.write_many(
            {"artificial_channel": {"artificial_channel_n": 1.0, "artificial_channel_E": 0.0}},
            scan_point=True,
        )
        self.assertTrue(result[-1].written)
        self.assertLessEqual(max(self.lab.drivers["g1"].levels), 3.0)
        np.testing.assert_allclose(self.lab.levels(), (0.5, 0.5))


class ShiftCompensationHistoryTests(unittest.TestCase):
    """Target ``g2_plain`` follows source ``g1_plain`` by a line of slope 0.5."""

    def setUp(self):
        self.lab = GateLab(self, channel="plain")
        self.logic = self.lab.channels.compensation

    def mapping(self, **reads):
        mapping = self.logic.add_mapping()
        self.logic.set_points(mapping.mapping_id, [0.0, 1.0, 2.0], [0.0, 0.5, 1.0])
        self.logic.update_mapping(
            mapping.mapping_id, source_set="g1_plain", target_set="g2_plain",
            source_read=reads.get("source", HISTORY), target_read=reads.get("target", HISTORY),
        )
        self.logic.fit(mapping.mapping_id, model="polynomial", options={"order": 1})
        self.lab.channels.change_compensation(lambda: self.logic.activate(mapping.mapping_id))
        return mapping

    def test_a_source_write_uses_the_last_set_values(self):
        self.mapping()
        self.lab.service.write("g1_plain", 0.0)
        self.lab.service.write("g2_plain", 1.0)
        for driver in self.lab.drivers.values():
            driver.noise = [0.05] * 100
        self.lab.clear()
        for value in np.linspace(0.0, 2.0, 21):
            self.lab.service.write("compensated_source_g1_plain", float(value))
        self.assertAlmostEqual(self.lab.drivers["g2"].level, 2.0)
        self.assertEqual(self.lab.drivers["g2"].reads, 0)
        self.assertAlmostEqual(self.lab.service.read("compensated_target_g2_plain"), 2.0)

    def test_history_needs_a_declarative_set_channel(self):
        mapping = self.mapping()
        self.lab.channels.change_compensation(lambda: self.logic.deactivate(mapping.mapping_id))
        self.logic._history_channels = frozenset({"g1_plain"})
        problems = self.logic.activation_problems(
            mapping, {"g1_plain", "g2_plain"}, {"g1_plain", "g2_plain"}
        )
        self.assertEqual(problems, ["'g2_plain' has no History; choose a channel as its readback"])

    def test_an_artificial_channel_over_a_compensated_target_takes_the_correction_off(self):
        self.mapping()
        self.lab.service.write("g1_plain", 1.0)  # the correction is 0.5 now
        self.lab.service.write("compensated_target_g2_plain", 0.25)
        self.assertAlmostEqual(self.lab.drivers["g2"].level, 0.75)
        self.assertIn("compensated_target_g2_plain", self.lab.channels.catalog.history_channels)
        for source in (HISTORY, "g2_plain"):
            self.assertAlmostEqual(
                self.lab.service.readback("compensated_target_g2_plain", source), 0.25
            )

    def test_old_mapping_files_keep_their_readback(self):
        payload = {
            "format": "zmeter.shift_compensation_set", "version": 1,
            "mappings": [{
                "id": "abc", "points": {"source": [0.0, 1.0], "shift": [0.0, 0.5]},
                "channels": {"source_set": "g1_plain", "source_read": "g1_plain",
                             "target_set": "g2_plain", "target_read": "g2_V"},
                "model": "polynomial", "options": {"order": 1}, "active": False,
            }],
        }
        (mapping,) = mappings_from_set_payload(payload)
        self.assertEqual(mapping.channels, ("g1_plain", "g1_plain", "g2_plain", "g2_V"))
        self.assertEqual(mapping.to_dict()["channels"]["source_read"], "g1_plain")


if __name__ == "__main__":
    unittest.main()
