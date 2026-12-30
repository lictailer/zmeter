"""Two gates that ramp together (phase 2 U3): the shared plan, the Runners in
step, stops and errors, and the artificial channel over them. Fake drivers, no
hardware."""

import threading
import time
import unittest
from unittest import mock

from tests.gate_devices import GateLab
from zcore.channels.results import WriteSource, WriteStatus
from zcore.ramp_group import Leg, plan_steps
from zcore.runner import Operation, Source


def leg(start, target, rate, interval=0.05, threshold=0.0):
    return Leg(start, target, rate, interval, threshold)


class PlanTests(unittest.TestCase):
    def test_the_longest_time_is_used_for_all(self):
        steps, period = plan_steps([leg(0, 2, 1.0), leg(0, 1, 1.0)])
        self.assertEqual(steps, 40)
        self.assertAlmostEqual(steps * period, 2.0)

    def test_a_slow_rate_can_decide_over_a_long_distance(self):
        steps, period = plan_steps([leg(0, 2, 10.0), leg(0, 1, 0.5)])
        self.assertAlmostEqual(steps * period, 2.0)

    def test_no_step_is_larger_than_the_rate_or_the_interval_allow(self):
        legs = [leg(0, 1.37, 1.0), leg(0.2, -0.9, 0.7, interval=0.02)]
        steps, period = plan_steps(legs)
        self.assertLessEqual(period, 0.02 + 1e-12)
        for each in legs:
            self.assertLessEqual(each.distance / steps, each.rate * period + 1e-12)

    def test_the_threshold_is_compared_with_the_whole_move_of_every_output(self):
        self.assertEqual(plan_steps([leg(0, 0.4, 1, threshold=0.5), leg(0, 0.5, 1, threshold=0.5)]), (1, 0.0))
        steps, _period = plan_steps([leg(0, 0.4, 1, threshold=0.5), leg(0, 0.6, 1, threshold=0.5)])
        self.assertGreater(steps, 1)


class GateCase(unittest.TestCase):
    def lab(self, **options):
        self.lab_ = GateLab(self, **options)
        self.g1, self.g2 = self.lab_.drivers["g1"], self.lab_.drivers["g2"]
        return self.lab_

    def move(self, x, y, **options):
        return self.lab_.service.ramp_together({"g1_V": x, "g2_V": y}, **options)


class ServiceTests(GateCase):
    def test_different_rates_and_distances_start_and_arrive_together(self):
        self.lab()
        self.g1.rate, self.g2.rate = 10.0, 4.0
        self.g2.level = 1.0
        results = self.move(1.0, 0.2)  # 0.1 s alone, 0.2 s alone
        self.assertTrue(all(result.written for result in results))
        self.assertEqual(self.lab_.levels(), (1.0, 0.2))
        self.assertEqual(len(self.g1.writes), len(self.g2.writes))
        for (t1, v1), (t2, v2) in zip(self.g1.writes, self.g2.writes):
            self.assertLess(abs(t1 - t2), 0.05)
            self.assertAlmostEqual(v1, (1.0 - v2) / 0.8, places=9)  # a straight line
        took = self.g1.writes[-1][0] - self.g1.writes[0][0]
        self.assertGreaterEqual(took, 0.2 * (1 - 1 / len(self.g1.writes)) - 0.02)

    def test_no_step_is_above_the_rate_of_either_gate(self):
        self.lab()
        self.g1.rate, self.g2.rate = 10.0, 5.0
        self.move(-0.7, 0.9)
        for driver in (self.g1, self.g2):
            previous = 0.0
            for _time, value in driver.writes:
                self.assertLessEqual(abs(value - previous), driver.rate * 0.01 + 1e-9)
                previous = value

    def test_a_slow_instrument_slows_the_other_one(self):
        self.lab()
        self.g2.on_write = lambda _value: time.sleep(0.03)
        self.move(0.4, 0.4)
        for (t1, _v1), (t2, _v2) in zip(self.g1.writes, self.g2.writes):
            self.assertLess(abs(t1 - t2), 0.03)
        steps = len(self.g1.writes)
        self.assertGreaterEqual(self.g1.writes[-1][0] - self.g1.writes[0][0], 0.03 * (steps - 1) - 0.02)

    def test_both_below_their_threshold_is_one_write_each(self):
        self.lab()
        self.g1.threshold = self.g2.threshold = 0.5
        self.move(0.5, -0.3)
        self.assertEqual((self.g1.levels, self.g2.levels), ([0.5], [-0.3]))
        self.move(1.1, -0.3)  # one gate above it: both ramp
        self.assertGreater(len(self.g1.levels), 3)

    def test_a_gate_that_stays_is_written_once(self):
        self.lab()
        self.move(0.5, 0.0)
        self.assertEqual(self.g2.levels, [0.0])
        self.assertGreater(len(self.g1.levels), 3)

    def test_a_stop_ends_both_at_the_same_step(self):
        self.lab()
        stop = threading.Event()
        self.g1.on_write = lambda value: value > 0.3 and stop.set()
        results = self.move(5.0, -5.0, should_stop=stop.is_set)
        self.assertEqual({result.status for result in results}, {WriteStatus.ABORTED})
        self.assertEqual(self.g1.level, -self.g2.level)
        self.assertLess(self.g1.level, 1.0)

    def test_a_halt_of_one_device_stops_both(self):
        self.lab()
        halted = threading.Event()

        def halt(value):
            if value > 0.3 and not halted.is_set():
                halted.set()
                threading.Thread(target=self.lab_.runners["g2"].halt).start()

        self.g1.on_write = halt
        results = self.move(5.0, -5.0)
        self.assertEqual({result.status for result in results}, {WriteStatus.ABORTED})
        self.assertLess(abs(self.g1.level), 2.0)
        self.assertAlmostEqual(self.g1.level, -self.g2.level, delta=0.11)

    def test_an_error_of_one_gate_stops_the_other_and_is_raised(self):
        self.lab()

        def fail_later(value):
            if value > 0.3:
                self.g1.fail = OSError("VI_ERROR_TMO")

        self.g1.on_write = fail_later
        with self.assertRaisesRegex(RuntimeError, "VI_ERROR_TMO"):
            self.move(5.0, -5.0)
        self.assertLess(abs(self.g2.level), 1.0)
        level = self.g2.level
        time.sleep(0.05)
        self.assertEqual(self.g2.level, level)

    def lab_with_log(self):
        lab, lines = self.lab(), []
        lab.service._log = lambda level, message: lines.append((level, message))
        return lab, lines

    def test_a_gate_that_cannot_be_read_stays_and_the_other_one_arrives(self):
        lab, lines = self.lab_with_log()
        self.g2.noise = [float("nan")] * 5
        with self.assertRaisesRegex(RuntimeError, "g2.*start value"):
            self.move(1.0, 1.0)
        self.assertEqual(self.g2.writes, [])
        self.assertEqual(self.g1.level, 1.0)
        steps = [b - a for a, b in zip([0.0, *self.g1.levels], self.g1.levels)]
        self.assertLessEqual(max(steps), 0.1 + 1e-9)  # its own ramp, no jump
        self.assertEqual([level for level, _message in lines], ["WARNING"])
        self.assertIn("The present value of g2_V cannot be read", lines[0][1])
        self.assertEqual(lab.service.record.latest_write("g1_V").value, 1.0)
        self.assertIsNone(lab.service.record.latest_write("g2_V"))

    def test_a_gate_that_can_be_read_again_ramps_on_its_own(self):
        _lab, lines = self.lab_with_log()
        self.g1.rate, self.g2.rate = 20.0, 5.0
        self.g2.noise = [float("nan")]
        shown = []
        results = self.move(1.0, 1.0, on_step=shown.append)
        self.assertTrue(all(result.written for result in results))
        self.assertEqual(shown[-1], {"g1_V": 1.0, "g2_V": 1.0})
        self.assertEqual((self.g1.level, self.g2.level), (1.0, 1.0))
        self.assertLess(self.g1.writes[-1][0], self.g2.writes[-1][0])  # each at its own rate
        for driver in (self.g1, self.g2):
            steps = [b - a for a, b in zip([0.0, *driver.levels], driver.levels)]
            self.assertLessEqual(max(steps), driver.rate * 0.01 + 1e-9)
        self.assertEqual(len(lines), 1)

    def test_a_disconnected_gate_does_not_keep_the_other_one(self):
        self.lab()
        self.lab_.runners["g2"].disconnect(source=Source.TEST)
        with self.assertRaisesRegex(RuntimeError, "not connected"):
            self.move(1.0, 1.0)
        self.assertEqual((self.g1.level, self.g2.writes), (1.0, []))

    def test_stop_ends_a_move_on_its_own(self):
        self.lab()
        stop = threading.Event()
        self.g2.noise = [float("nan")]
        self.g1.on_write = lambda value: value > 0.3 and stop.set()
        results = self.move(5.0, -5.0, should_stop=stop.is_set)
        self.assertEqual({result.status for result in results}, {WriteStatus.ABORTED})
        self.assertLess(self.g1.level, 1.0)
        self.assertLess(abs(self.g2.level), 1.0)

    def test_an_error_on_the_way_stops_a_move_on_its_own(self):
        self.lab()
        self.g2.noise = [float("nan")]

        def fail_later(value):
            if value > 0.3:
                self.g1.fail = OSError("VI_ERROR_TMO")

        self.g1.on_write = fail_later
        with self.assertRaisesRegex(RuntimeError, "VI_ERROR_TMO"):
            self.move(5.0, -5.0)
        self.assertLess(abs(self.g2.level), 1.0)

    def test_the_write_log_tells_the_gate_that_moved_from_the_other(self):
        lab = self.lab()
        rows = []
        lab.service.audit = type("Audit", (), {"record": lambda _self, *row: rows.append(row)})()
        self.g2.noise = [float("nan")] * 5
        with self.assertRaises(RuntimeError):
            lab.pair.set_artificial_channel_values(1.0, 0.0)
        self.assertEqual([(row[1], row[3]) for row in rows], [("g1_V", "written"), ("g2_V", "error")])
        self.assertEqual((lab.pair.state["g1_V"], lab.pair.state["g2_V"]), (0.5, "Unknown"))
        self.assertEqual(lab.pair.state["n"], "Unknown")
        self.g2.noise = []
        lab.pair.set_artificial_channel_values(0.0, 0.0)
        rows.clear()
        self.g2.noise = [float("nan")] * 5
        with self.assertRaises(RuntimeError):
            lab.write("n", 1.0, source=WriteSource.QUEUE)
        self.assertEqual(
            [(row[1], row[3]) for row in rows],
            [("g1_V", "written"), ("artificial_channel_n", "error")],
        )

    def test_a_read_that_times_out_does_not_keep_the_other_one(self):
        lab, lines = self.lab_with_log()
        lab.runners["g2"].default_timeout_s = 0.1
        free = threading.Event()
        self.addCleanup(free.set)
        self.g2.get_level = lambda: free.wait(5) and 0.0
        with self.assertRaises(RuntimeError):
            self.move(1.0, 1.0)
        self.assertEqual((self.g1.level, self.g2.writes, len(lines)), (1.0, [], 1))

    def test_a_busy_gate_moves_neither(self):
        lab, lines = self.lab_with_log()
        lab.runners["g2"].default_timeout_s = 0.1
        busy, free = threading.Event(), threading.Event()
        self.addCleanup(free.set)
        self.g2.set_offset = lambda _value: (busy.set(), free.wait(5))
        lab.runners["g2"].submit(Operation.set("offset", 0.1, source=Source.PANEL, timeout=5.0))
        busy.wait(5)
        with self.assertRaises(RuntimeError):
            self.move(1.0, 1.0)
        self.assertEqual((self.g1.writes, self.g2.writes, lines), ([], [], []))

    def test_a_refused_call_moves_neither_unless_the_gate_is_disconnected(self):
        lab, _lines = self.lab_with_log()
        bind = lab.host.bind

        def refuse(name, generation, call):
            if name == "g2":
                raise RuntimeError("g2 is refused")
            return bind(name, generation, call)

        lab.host.bind = refuse
        with self.assertRaisesRegex(RuntimeError, "g2 is refused"):
            self.move(1.0, 1.0)
        self.assertEqual(self.g1.writes, [])
        lab.runners["g2"].disconnect(source=Source.TEST)
        with self.assertRaisesRegex(RuntimeError, "g2 is refused"):
            self.move(1.0, 1.0)
        self.assertEqual(self.g1.level, 1.0)

    def test_a_halt_ends_a_move_on_its_own(self):
        for halted in ("g1", "g2"):
            with self.subTest(halted=halted):
                self.lab()
                self.g2.noise = [float("nan")] * 5
                done = threading.Event()

                def halt(value):
                    if value > 0.3 and not done.is_set():
                        done.set()
                        threading.Thread(target=self.lab_.runners[halted].halt).start()

                self.g1.on_write = halt
                results = self.move(5.0, -5.0)
                self.assertEqual({result.status for result in results}, {WriteStatus.ABORTED})
                self.assertLess(self.g1.level, 2.0)
                self.assertEqual(self.g2.writes, [])

    def test_no_gate_that_can_be_read_moves_none(self):
        self.lab()
        self.g1.noise, self.g2.noise = [float("nan")] * 5, [float("nan")] * 5
        with self.assertRaisesRegex(RuntimeError, "g1.*start value"):
            self.move(1.0, 1.0)
        self.assertEqual((self.g1.writes, self.g2.writes), ([], []))

    def test_an_unreadable_gate_does_not_pass_a_refused_target(self):
        self.lab()
        self.g2.noise = [float("nan")] * 5
        results = self.move(30.0, 1.0)
        self.assertEqual([result.channel for result in results if result.refused], ["g1_V"])
        self.assertEqual((self.g1.writes, self.g2.writes), ([], []))

    def test_a_refused_target_moves_neither(self):
        self.lab()
        results = self.move(1.0, 30.0)
        self.assertEqual([result.channel for result in results if result.refused], ["g2_V"])
        self.lab_.channels.set_scan_range_limits({("g1", "V"): (-0.5, 0.5)})
        results = self.move(1.0, 1.0)
        self.assertEqual([result.channel for result in results if result.refused], ["g1_V"])
        self.assertEqual((self.g1.writes, self.g2.writes), ([], []))

    def test_only_outputs_with_a_declared_ramp_move_together(self):
        service = self.lab().service
        self.assertTrue(service.ramps_together(["g1_V", "g2_V"]))
        for pair in (["g1_V", "g2_plain"], ["g1_V", "nowhere_V"], ["g1_V", "g1_V"]):
            self.assertFalse(service.ramps_together(pair))
        self.assertIsNone(service.ramp_together({"g1_V": 1.0, "g2_plain": 1.0}))
        self.assertEqual(self.lab_.levels(), (0.0, 0.0))

    def test_two_moves_over_the_same_gates_take_turns(self):
        self.lab()
        results = []
        moves = [
            threading.Thread(target=lambda: results.append(self.move(0.5, 0.5))),
            threading.Thread(
                target=lambda: results.append(
                    self.lab_.service.ramp_together({"g2_V": -0.5, "g1_V": -0.5})
                )
            ),
        ]
        for move in moves:
            move.start()
        for move in moves:
            move.join(10)
        self.assertEqual(len(results), 2)
        self.assertTrue(all(result.written for move in results for result in move))
        self.assertEqual(self.g1.level, self.g2.level)

    def test_the_history_and_the_record_hold_the_target(self):
        self.lab()
        self.move(0.5, -0.5)
        self.assertEqual(self.lab_.service.history("g2_V"), -0.5)
        self.assertEqual(self.lab_.channels.record.latest_write("g2_V").value, -0.5)


class ArtificialTests(GateCase):
    def test_a_large_n_move_follows_the_ramp_of_the_gates(self):
        lab = self.lab()
        self.g1.rate = self.g2.rate = 5.0
        states = []
        lab.pair.events.subscribe(lambda event: states.append(getattr(event, "state", None)))
        started = time.monotonic()
        self.assertTrue(lab.write("n", 4.0).written)  # 2 V on each gate
        self.assertGreaterEqual(time.monotonic() - started, 0.38)
        self.assertEqual(lab.levels(), (2.0, 2.0))
        self.assertLessEqual(max(b - a for a, b in zip(self.g1.levels, self.g1.levels[1:])), 0.05 + 1e-9)
        self.assertGreater(len([state for state in states if state]), 5)  # the window follows

    def test_a_sweep_of_n_keeps_e(self):
        lab = self.lab()
        lab.pair.set_artificial_channel_values(0.0, 0.4)
        self.g1.noise = [1e-3] * 20
        for n in (0.1, 0.2, 0.3):
            self.assertTrue(lab.write("n", n, scan_point=True).written)
        x, y = lab.levels()
        self.assertAlmostEqual(x + y, 0.3)
        self.assertAlmostEqual(x - y, 0.4)

    def test_outside_the_limits_of_the_window_nothing_moves(self):
        lab = self.lab(limits=(-1.0, 1.0))
        result = lab.write("n", 3.0, scan_point=True)
        self.assertTrue(result.refused_by_virtual)
        self.assertEqual((self.g1.writes, self.g2.writes), ([], []))

    def test_a_scan_range_refusal_moves_neither_gate(self):
        lab = self.lab()
        lab.channels.set_scan_range_limits({("g2", "V"): (-0.1, 0.1)})
        result = lab.write("n", 1.0, scan_point=True)
        self.assertTrue(result.refused)
        self.assertIn("outside scan limit", result.reason)
        self.assertEqual((self.g1.writes, self.g2.writes), ([], []))
        self.assertTrue(lab.write("n", 0.1, scan_point=True).written)

    def test_stop_ends_the_move_and_the_next_one_starts_from_there(self):
        lab = self.lab()
        self.g1.on_write = lambda value: value > 0.3 and lab.pair.stop()
        answer = lab.pair.set_artificial_channel_values(10.0, 0.0)
        self.assertTrue(answer["aborted"])
        self.assertFalse(lab.pair.moving)
        stopped = self.g1.level
        self.assertLess(stopped, 1.0)
        self.g1.on_write = None
        lab.clear()
        self.assertTrue(lab.write("n", 0.0).written)
        self.assertLessEqual(self.g1.levels[0], stopped)
        self.assertEqual(lab.levels(), (0.0, 0.0))

    def test_a_force_stop_ends_a_scan_write_as_aborted(self):
        lab = self.lab()

        def force_stop(value):
            if value > 0.3:
                lab.channels.stop_requested = True

        self.g1.on_write = force_stop
        self.assertIs(lab.write("n", 10.0, scan_point=True).status, WriteStatus.ABORTED)

    def test_the_channel_list_cannot_change_during_a_move(self):
        lab = self.lab()
        seen = []
        self.g1.on_write = lambda _value: seen.append(lab.channels.blockers())
        lab.pair.set_artificial_channel_values(0.2, 0.0)
        self.assertIn(("an artificial channel is moving",), seen)
        self.assertEqual(lab.channels.blockers(), ())

    def test_a_write_waits_for_the_move_of_the_window(self):
        lab = self.lab()
        started = threading.Event()
        self.g1.on_write = lambda _value: started.set()
        window = threading.Thread(target=lambda: lab.pair.set_artificial_channel_values(2.0, 0.0))
        window.start()
        started.wait(5)
        self.assertTrue(lab.write("n", 0.2).written)
        window.join(5)
        self.assertEqual(lab.levels(), (0.1, 0.1))
        self.assertIn(1.0, self.g1.levels)

    def test_a_window_move_is_recorded_once_per_gate(self):
        lab = self.lab()
        rows = []
        lab.service.audit = type("Audit", (), {"record": lambda _self, *row: rows.append(row)})()
        lab.pair.set_artificial_channel_values(1.0, 0.0)
        self.assertEqual(
            [(row[0], row[1], row[2]) for row in rows],
            [(WriteSource.WINDOW.value, "g1_V", 0.5), (WriteSource.WINDOW.value, "g2_V", 0.5)],
        )

    def test_a_gate_keeps_its_rate_next_to_an_output_without_a_ramp(self):
        """It moves first, and then the other one in small steps."""
        lab = self.lab()
        lab.pair.RAMP_INTER_STEP_DELAY_S = 0.0
        lab.configure("g1_V", "g2_plain", limits=(-10.0, 10.0))
        self.g1.rate, self.g1.threshold = 20.0, 0.5
        for source in (lambda n: lab.write("n", n), lambda n: lab.pair.set_artificial_channel_values(n, 0.0)):
            lab.clear()
            start = self.g1.level
            source(4.0 if start == 0.0 else 0.0)
            path = [start, *self.g1.levels]
            self.assertEqual(len(self.g1.levels), 10)  # 0.2 V, not the threshold
            self.assertAlmostEqual(max(abs(b - a) for a, b in zip(path, path[1:])), 0.2)
            self.assertEqual(len(self.g2.levels), 10)  # 1/100 of 20 V
            self.assertGreaterEqual(self.g2.writes[0][0], self.g1.writes[-1][0])
            self.assertEqual(lab.levels(), (2.0 - start, 2.0 - start))

    def test_a_stop_between_the_two_outputs_and_the_next_move(self):
        lab = self.lab()
        lab.pair.RAMP_INTER_STEP_DELAY_S = 0.0
        lab.configure("g1_V", "g2_plain", limits=(-10.0, 10.0))
        self.g1.rate = 50.0
        self.g2.on_write = lambda value: value > 0.5 and lab.pair.stop()
        self.assertFalse(lab.write("n", 4.0).written)
        self.assertEqual(self.g1.level, 2.0)
        stopped = self.g2.level
        self.assertLess(stopped, 0.8)
        self.assertAlmostEqual(lab.pair.state["n"], 2.0 + stopped)
        self.g2.on_write = None
        lab.clear()
        lab.pair.set_artificial_channel_values(4.0, 0.0)
        self.assertLessEqual(self.g2.levels[0] - stopped, 0.2 + 1e-9)
        self.assertEqual(lab.levels(), (2.0, 2.0))

    def test_many_moves_never_change_a_ramp_rate(self):
        """The output with the shorter way is slowed down for one move only:
        the last move is as fast as the first one."""
        lab = self.lab()
        self.g1.rate, self.g2.rate = 40.0, 20.0
        counts = []
        with mock.patch.object(type(self.g1), "set_rate") as set_rate:
            for n, e in ((1.0, 0.9), (0.0, 0.0), (1.0, -0.9), (0.0, 0.0)) * 8:
                lab.clear()
                lab.pair.set_artificial_channel_values(n, e)
                counts.append((len(self.g1.writes), len(self.g2.writes)))
        set_rate.assert_not_called()
        self.assertEqual((self.g1.rate, self.g2.rate), (40.0, 20.0))
        # 0.95 V and 0.05 V, steps of 0.4 V and 0.2 V: the longer one decides.
        self.assertEqual(counts, [(3, 3), (3, 3), (5, 5), (5, 5)] * 8)


class DirectOutputTests(GateCase):
    """The Ramp tick of an output whose device declares no ramp (U9)."""

    def configure(self, output_x, output_y, **ramp):
        lab = self.lab()
        lab.pair.RAMP_INTER_STEP_DELAY_S = 0.0
        lab.configure(output_x, output_y, limits=(-10.0, 10.0), ramp=ramp)
        return lab

    def test_without_the_tick_both_get_the_target_in_one_write(self):
        lab = self.configure("g1_plain", "g2_plain", x=False, y=False)
        self.assertTrue(lab.write("n", 8.0).written)
        lab.pair.set_artificial_channel_values(0.0, 6.0)
        self.assertEqual((self.g1.levels, self.g2.levels), ([4.0, 3.0], [4.0, -3.0]))
        self.assertTrue(lab.write("n", 40.0).refused)  # the limits stay
        self.assertEqual(lab.levels(), (3.0, -3.0))

    def test_the_default_is_the_ramp(self):
        lab = self.configure("g1_plain", "g2_plain")
        lab.write("n", 8.0)
        self.assertGreater(len(self.g1.levels), 10)
        self.assertEqual(lab.pair.to_config()["ramp"], {"x": True, "y": True})

    def test_one_output_at_once_and_the_other_in_steps(self):
        lab = self.configure("g1_plain", "g2_plain", x=False)
        lab.write("n", 8.0)
        self.assertEqual(set(self.g1.levels), {4.0})
        steps = [b - a for a, b in zip([0.0, *self.g2.levels], self.g2.levels)]
        self.assertEqual(len(steps), 20)
        self.assertAlmostEqual(max(steps), 0.2)
        self.assertEqual(lab.levels(), (4.0, 4.0))

    def test_a_declared_ramp_and_a_direct_write(self):
        lab = self.configure("g1_plain", "g2_V", x=False)
        self.g2.rate = 50.0
        self.assertTrue(lab.write("n", 8.0).written)
        self.assertEqual(len(self.g2.levels), 8)  # 0.5 V each
        self.assertEqual((self.g1.levels, self.g2.levels[-1]), ([4.0], 4.0))
        self.assertEqual(lab.pair.read_channel_value("n"), 8.0)

    def test_a_declared_ramp_without_the_tick_is_refused(self):
        lab = self.configure("g1_plain", "g2_V", x=False)
        before = lab.pair.to_config()
        with self.assertRaisesRegex(ValueError, "g2_V ramps it: tick Ramp"):
            lab.channels.change_artificial(
                lambda: lab.pair.apply_config({**before, "ramp": {"x": False, "y": False}})
            )
        self.assertEqual(lab.pair.to_config(), before)

    def test_a_stop_during_the_ramp_leaves_the_direct_output(self):
        lab = self.configure("g1_plain", "g2_V", x=False)
        self.g2.on_write = lambda value: value > 1.0 and lab.pair.stop()
        self.assertFalse(lab.write("n", 8.0).written)
        self.assertEqual(self.g1.levels, [])
        self.assertLess(self.g2.level, 2.0)


class CompensatedTargetTests(GateCase):
    """A compensated target ramps with its correction added."""

    def setUp(self):
        lab = self.lab(gates=("g1", "g2", "g3"))
        self.logic = lab.channels.compensation

        def add():
            mapping = self.logic.add_mapping(
                source_set="g1_plain", source_read="g1_V", target_set="g2_V", target_read="g2_V"
            )
            self.logic.set_points(mapping.mapping_id, [-20.0, 0.0, 20.0], [-2.0, 0.0, 2.0])
            self.logic.fit(mapping.mapping_id, "polynomial", {"order": 1})
            self.logic.activate(mapping.mapping_id)

        lab.channels.change_compensation(add)

    def test_an_output_that_is_the_source_is_not_ramped_with_it(self):
        self.assertFalse(
            self.lab_.service.ramps_together(["g1_V", "compensated_target_g2_V"])
        )

    def test_the_correction_is_added_and_taken_off_again(self):
        self.g1.level = 5.0
        steps = []
        results = self.lab_.service.ramp_together(
            {"compensated_target_g2_V": 1.0}, on_step=steps.append
        )
        self.assertTrue(results[0].written)
        self.assertAlmostEqual(self.g2.level, 1.0 + (self.g1.level + 20.0) * 0.1)  # from the first point
        self.assertAlmostEqual(steps[-1]["compensated_target_g2_V"], 1.0)

    def test_the_correction_is_added_on_its_own_ramp_too(self):
        self.g1.level = 5.0
        self.g2.noise = [float("nan")]
        service, g3 = self.lab_.service, self.lab_.drivers["g3"]
        results = service.ramp_together({"compensated_target_g2_V": 1.0, "g3_V": 0.5})
        self.assertTrue(all(result.written for result in results))
        self.assertAlmostEqual(self.g2.level, 1.0 + (self.g1.level + 20.0) * 0.1)
        self.assertEqual(g3.level, 0.5)
        self.assertEqual(service.record.latest_write("compensated_target_g2_V").value, 1.0)
        self.assertAlmostEqual(service.record.latest_write("g2_V").value, self.g2.level)


if __name__ == "__main__":
    unittest.main()
