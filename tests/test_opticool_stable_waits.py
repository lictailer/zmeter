"""OptiCool stable waits against a simulated cryostat and clock (no hardware)."""

import unittest
from unittest import mock

from devices.opticool import opticool_logic
from devices.opticool.opticool_logic import OptiCool_Logic


class FakeClock:
    def __init__(self):
        self.now = 1000.0

    def monotonic(self):
        return self.now

    def sleep(self, seconds):
        self.now += seconds


class FakeOptiCool:
    """Keeps reporting the previous settled state for ``lag_s`` after a set."""

    RAMP_S = 5.0

    def __init__(self, clock, start, settled, *, lag_s=0.0, refused=False,
                 final_status=None, final_offset=0.0):
        self.clock = clock
        self.start = self.target = start
        self.settled = settled
        self.lag_s = lag_s
        self.refused = refused
        self.final_status = final_status or settled
        self.final_offset = final_offset
        self.set_time = clock.now
        self.on_read = None

    def _set(self, value):
        if not self.refused:
            self.target = value
            self.set_time = self.clock.now

    def _get(self):
        if self.on_read is not None:
            self.on_read()
        elapsed = self.clock.now - self.set_time - self.lag_s
        if self.refused or elapsed < 0:
            return [0, self.start, self.settled]
        if elapsed < self.RAMP_S:
            step = (self.target - self.start) * elapsed / self.RAMP_S
            return [0, self.start + step, "Moving"]
        return [0, self.target + self.final_offset, self.final_status]

    set_field = set_temperature = _set
    get_field = get_temperature = _get


class OptiCoolStableWaitTests(unittest.TestCase):
    def setUp(self):
        self.clock = FakeClock()
        patcher = mock.patch.object(opticool_logic, "time", self.clock)
        patcher.start()
        self.addCleanup(patcher.stop)

    def _logic(self, start, settled, **options):
        logic = OptiCool_Logic()
        logic.is_connected = True
        logic.hardware = FakeOptiCool(self.clock, start, settled, **options)
        return logic

    def _field(self, start_t=0.0, **options):
        # The vendor interface uses gauss; the logic boundary uses tesla.
        return self._logic(start_t * 10000, "Holding", **options)

    def _temperature(self, start_k=300.0, **options):
        return self._logic(start_k, "Stable", **options)

    def test_field_wait_ignores_stale_holding_status(self):
        for lag_s in (0.0, 0.02, 0.5, 3.0):
            with self.subTest(lag_s=lag_s):
                logic = self._field(lag_s=lag_s)
                logic.set_field_stable(1.0)
                self.assertAlmostEqual(logic.get_field(), 1.0)
                self.assertIsNone(logic.current_wait_mode)

    def test_field_wait_ignores_stale_status_for_step_inside_tolerance(self):
        logic = self._field(1.0, lag_s=0.5)
        logic.set_field_stable(1.001)
        self.assertAlmostEqual(logic.get_field(), 1.001)

    def test_field_wait_finishes_when_already_at_target(self):
        logic = self._field(1.0)
        started = self.clock.now
        logic.set_field_stable(1.0)
        self.assertLess(self.clock.now - started, 10)

    def test_field_wait_raises_when_command_is_refused(self):
        logic = self._field(refused=True)
        with self.assertRaisesRegex(RuntimeError, "not at the target 1.000000 T"):
            logic.set_field_stable(1.0)
        self.assertIsNone(logic.current_wait_mode)

    def test_field_wait_can_be_aborted_during_ramp(self):
        logic = self._field()
        started = self.clock.now

        def abort_after_two_seconds():
            if self.clock.now - started > 2:
                logic.abort_stable_wait_requested = True

        logic.hardware.on_read = abort_after_two_seconds
        logic.set_field_stable(1.0)
        self.assertFalse(logic.abort_stable_wait_requested)
        self.assertIsNone(logic.current_wait_mode)
        logic.hardware.on_read = None
        self.assertLess(logic.get_field(), 0.5)

    def test_temperature_wait_ignores_stale_stable_status(self):
        for lag_s in (0.0, 0.5, 10.0):
            with self.subTest(lag_s=lag_s):
                logic = self._temperature(lag_s=lag_s)
                logic.set_temperature_stable(10.0)
                self.assertAlmostEqual(logic.get_temperature(), 10.0)

    def test_flat_temperature_finishes_only_near_target(self):
        logic = self._temperature(final_status="Near", final_offset=0.01)
        logic.set_temperature_stable(2.0)
        self.assertAlmostEqual(logic.get_temperature(), 2.01)

        logic = self._temperature(final_status="Near", final_offset=1.0)
        started = self.clock.now

        def abort_after_two_minutes():
            if self.clock.now - started > 120:
                logic.abort_stable_wait_requested = True

        logic.hardware.on_read = abort_after_two_minutes
        logic.set_temperature_stable(2.0)
        self.assertGreater(self.clock.now - started, 120)

    def test_temperature_wait_raises_when_stable_elsewhere(self):
        logic = self._temperature(final_offset=5.0)
        with self.assertRaisesRegex(RuntimeError, "not at the target 10.00000 K"):
            logic.set_temperature_stable(10.0)


if __name__ == "__main__":
    unittest.main()
