"""Where a move of an artificial channel in small steps starts: the outputs
are where they were left, also after a refused write or a change on the
device's own panel (fake outputs, no hardware, no Qt)."""

from __future__ import annotations

import unittest

from tests.fake_channel_host import FakeChannelHost, FakeDevice
from tests.gate_devices import GateLab
from zcore.channels import WriteSource
from zcore.channels.session_channels import SessionChannels


class _Daq(FakeDevice):
    """Two outputs without a ramp of their own and without a History, like
    the NI drivers. ``noise`` is added to every reading."""

    def __init__(self):
        super().__init__(("AO0", "AO1"), ("AO0", "AO1"))
        self.values = {"AO0": 0.0, "AO1": 0.0}
        self.steps = []
        self.noise = 0.0

    def discover(self):
        def put(name):
            def write(value):
                self.steps.append(abs(float(value) - self.values[name]))
                self.values[name] = float(value)

            return write

        return (
            {name: put(name) for name in self.controls},
            {name: (lambda name=name: self.values[name] + self.noise) for name in self.readouts},
        )


class PanelWriteTests(unittest.TestCase):
    def setUp(self):
        self.daq = _Daq()
        self.channels = SessionChannels(FakeChannelHost({"nidaq_0": self.daq}))
        self.addCleanup(self.channels.close)
        entry = self.channels.artificial.entries[0]
        config = entry.channel.to_config()
        config["original_channel_limits"] = {"x": [-5.0, 5.0], "y": [-5.0, 5.0]}
        config["ramp_steps"] = {"step_percent": 1.0, "wait_ms": 0.0}
        self.channels.change_artificial(lambda: entry.channel.apply_config(config), entry.entry_id)
        self.pair = entry.channel
        self.write("n", 3.0)
        self.write("E", 0.0)
        self.daq.steps.clear()

    def write(self, name, value, **options):
        return self.channels.service.write(f"artificial_channel_{name}", value, WriteSource.SCAN, **options)

    def panel_sets_zero(self):
        self.daq.values.update(AO0=0.0, AO1=0.0)

    def test_a_scan_starts_from_a_value_set_on_the_device_panel(self):
        self.panel_sets_zero()
        self.channels.service.scan_boundary()
        self.write("E", 0.0, scan_point=True)
        self.write("n", 0.5, scan_point=True)
        self.assertLess(max(self.daq.steps), 0.2)
        self.assertEqual(self.daq.values, {"AO0": 0.25, "AO1": 0.25})

    def test_the_set_button_starts_from_a_value_set_on_the_device_panel(self):
        self.panel_sets_zero()
        self.pair.move({"n": 0.5, "E": 0.0})
        self.assertLess(max(self.daq.steps), 0.2)
        self.assertEqual(self.daq.values, {"AO0": 0.25, "AO1": 0.25})

    def test_noise_of_the_readings_does_not_move_the_other_value(self):
        for index in range(20):
            self.daq.noise = 0.01 if index % 2 else 0.02
            self.channels.service.scan_boundary()
            self.write("n", 3.0 + 0.01 * index, scan_point=True)
        self.assertAlmostEqual(self.daq.values["AO0"], self.daq.values["AO1"], places=9)


class RefusedStepTests(unittest.TestCase):
    """The scan range of g1 is narrower than the limits of the artificial
    channel."""

    def setUp(self):
        self.lab = GateLab(self, channel="plain")
        self.lab.pair.apply_configuration(
            "g1_plain", "g2_plain", "n", "E", self.lab.pair.default_coordinate_pairs,
            (-20.0, 20.0), (-20.0, 20.0), ramp_steps={"step_percent": 1.0, "wait_ms": 0.0},
        )
        self.lab.channels.set_scan_range_limits({("g1", "plain"): (-1.0, 1.0)})
        self.lab.write("n", 0.0, scan_point=True)
        self.lab.write("E", 0.0, scan_point=True)

    def test_the_position_is_the_real_one_and_the_next_point_is_reached(self):
        self.assertTrue(self.lab.write("n", 6.0, scan_point=True).refused)
        g1, g2 = self.lab.levels()
        self.assertLessEqual(g1, 1.0)
        self.assertEqual(g2, 3.0)
        self.assertEqual((self.lab.pair.state["g1_plain"], self.lab.pair.state["g2_plain"]), (g1, g2))
        self.lab.clear()
        result = self.lab.write("n", 1.0, scan_point=True)
        self.assertTrue(result.written, result.reason)
        self.assertEqual(self.lab.levels(), (0.5, 0.5))  # E is still the scan's 0
        self.assertLessEqual(max(self.lab.drivers["g1"].levels), 1.0)

    def test_a_move_of_the_window_is_not_shown_as_arrived(self):
        self.lab.pair.move({"n": 6.0, "E": 0.0})
        g1, g2 = self.lab.levels()
        self.assertEqual((self.lab.pair.state["g1_plain"], self.lab.pair.state["g2_plain"]), (g1, g2))
        self.assertAlmostEqual(self.lab.pair.state["n"], g1 + g2)


if __name__ == "__main__":
    unittest.main()
