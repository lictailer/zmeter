"""zcore.runner: ramps, cancellation, force stop, polling, safe values, the
MultiParameter read cache and wait_stable (phase 1, PR 5). Qt-free, fake
drivers.

Ramps use fast declarations (10 to 50 steps of 10 to 20 ms) so the tests stay
short. Threaded tests wait on events with bounded timeouts. The fake driver
fails the test if two driver calls overlap, except ``stop_hardware``, which
ADR 004 requires to be callable while another driver call is in progress. No
device package is imported and no hardware is touched.
"""

import threading
import time
import unittest

from zcore.devices import ArrayParameter, Device, MultiParameter, Parameter, Ramp, Stable
from zcore.events import ERROR, EventBus, LogEntry, Progress, ScanAdmission, StateChanged, ValueChanged
from zcore.results import Status
from zcore.runner import DeviceState, Operation, Runner, Source, StopReport

WAIT_S = 5.0  # upper bound for anything that should happen promptly


class Driver:
    """A fake instrument with a few named values.

    ``hold[name]`` (an Event) makes the next call of that method wait until it
    is set; ``entered[name]`` is set when such a call starts. ``fail[name]``
    raises once the method has been called ``fail_after[name]`` times.
    """
    def idn(self):
        return 'Fake,RAMP-TEST,0,1.0'


    def __init__(self):
        self.values = {
            "bias": 0.0,
            "steps": 0,
            "rate": 10.0,
            "enabled": True,
            "temperature": 300.0,
            "level": 0.0,
        }
        self.temperatures = []  # readings returned before the stored value
        self.xy = (0.1, 0.2, 0.3)
        self.calls = []
        self.hold = {}
        self.entered = {}
        self.fail = {}
        self.fail_after = {}
        self.set_delay = 0.0
        self.overlaps = 0
        self.stop_calls = 0
        self._active = 0
        self._lock = threading.Lock()

    def _call(self, name, *args):
        with self._lock:
            self._active += 1
            if self._active > 1:
                self.overlaps += 1
            self.calls.append((name, *args))
            count = sum(1 for call in self.calls if call[0] == name)
        try:
            if name in self.entered:
                self.entered[name].set()
            if name in self.hold:
                self.hold[name].wait(WAIT_S)
            if name in self.fail and count > self.fail_after.get(name, 0):
                raise self.fail[name]
        finally:
            with self._lock:
                self._active -= 1

    def connect(self, address, timeout_s):
        self._call("connect", address)

    def disconnect(self):
        self._call("disconnect")

    def get_bias(self):
        self._call("get_bias")
        return self.values["bias"]

    def set_bias(self, value):
        self._call("set_bias", value)
        if self.set_delay:
            time.sleep(self.set_delay)
        self.values["bias"] = value

    def get_steps(self):
        self._call("get_steps")
        return self.values["steps"]

    def set_steps(self, value):
        self._call("set_steps", value)
        self.values["steps"] = value

    def get_rate(self):
        self._call("get_rate")
        return self.values["rate"]

    def get_enabled(self):
        self._call("get_enabled")
        return self.values["enabled"]

    def set_enabled(self, value):
        self._call("set_enabled", value)
        self.values["enabled"] = value

    def get_temperature(self):
        self._call("get_temperature")
        if self.temperatures:
            return self.temperatures.pop(0)
        return self.values["temperature"]

    def set_temperature(self, value):
        self._call("set_temperature", value)
        self.values["temperature"] = value

    def get_level(self):
        self._call("get_level")
        return self.values["level"]

    def read_xyr(self):
        self._call("read_xyr")
        return self.xy

    def read_spectrum(self):
        self._call("read_spectrum")
        return [1.0, 2.0, 3.0]

    def stop(self):
        # Allowed while another call is in progress: not counted as overlap.
        self.stop_calls += 1
        self.calls.append(("stop",))
        for event in self.hold.values():
            event.set()

    def calls_of(self, name):
        return [call for call in self.calls if call[0] == name]


class RampDevice(Device):
    driver_class = Driver
    identify = "idn"

    bias = Parameter(
        float,
        unit="V",
        limits=(-10.0, 10.0),
        get="get_bias",
        set="set_bias",
        ramp=Ramp(rate=10.0, interval=0.01),  # 0.1 V per step
        safe=0.0,
        scan=True,
    )
    steps = Parameter(int, limits=(0, 100), get="get_steps", set="set_steps", ramp=Ramp(rate=200.0, interval=0.01))
    rate = Parameter(float, unit="V/s", get="get_rate")
    enabled = Parameter(bool, get="get_enabled", set="set_enabled", safe=False)
    temperature = Parameter(
        float,
        unit="K",
        limits=(1.0, 400.0),
        get="get_temperature",
        set="set_temperature",
        stable=Stable(tolerance=0.5, duration_s=0.1, timeout_s=1.0),
    )
    level = Parameter(float, get="get_level", poll=0.03)
    outputs = MultiParameter(("X", "Y", "R"), get="read_xyr", unit="V")
    spectrum = ArrayParameter(("wavelength",), (3,), get="read_spectrum", timeout=WAIT_S)

    def stop_hardware(self):
        self.driver.stop()


class NamedRateDevice(Device):
    driver_class = Driver
    identify = "idn"

    bias = Parameter(
        float, limits=(-10.0, 10.0), get="get_bias", set="set_bias", ramp=Ramp(rate="rate", interval=0.01)
    )
    rate = Parameter(float, get="get_rate")

    def stop_hardware(self):
        self.driver.stop()


class ThresholdDevice(Device):
    """``bias`` ramps 0.1 per step; moves of at most ``threshold`` (read from
    the driver's ``level`` value) are one write."""
    driver_class = Driver
    identify = "idn"

    bias = Parameter(
        float,
        limits=(-10.0, 10.0),
        get="get_bias",
        set="set_bias",
        ramp=Ramp(rate=10.0, interval=0.01, threshold="threshold"),
    )
    threshold = Parameter(float, get="get_level")

    def stop_hardware(self):
        self.driver.stop()


class FixedThresholdDevice(Device):
    driver_class = Driver
    identify = "idn"

    bias = Parameter(
        float,
        limits=(-10.0, 10.0),
        get="get_bias",
        set="set_bias",
        ramp=Ramp(rate=10.0, interval=0.01, threshold=0.25),
    )

    def stop_hardware(self):
        self.driver.stop()


class Recorder:
    def __init__(self, bus):
        self.events = []
        self._cond = threading.Condition()
        bus.subscribe(self)

    def __call__(self, event):
        with self._cond:
            self.events.append(event)
            self._cond.notify_all()

    def of(self, kind):
        with self._cond:
            return [e for e in self.events if isinstance(e, kind)]

    def wait_for(self, predicate, timeout=WAIT_S):
        with self._cond:
            ok = self._cond.wait_for(lambda: any(predicate(e) for e in self.events), timeout)
        if not ok:
            raise AssertionError("expected event did not arrive")

    def wait_count(self, predicate, count, timeout=WAIT_S):
        with self._cond:
            ok = self._cond.wait_for(
                lambda: sum(1 for e in self.events if predicate(e)) >= count, timeout
            )
        if not ok:
            raise AssertionError(f"fewer than {count} matching events arrived")

    def clear(self):
        with self._cond:
            self.events.clear()


class Case(unittest.TestCase):
    device_class = RampDevice
    runner_options = {}

    def setUp(self):
        self.driver = Driver()
        self.device = self.device_class(driver=self.driver)
        self.bus = EventBus()
        self.recorder = Recorder(self.bus)
        self.runner = Runner(self.device, name="ramp_0", bus=self.bus, **self.runner_options)
        self.addCleanup(self._shutdown)

    def _shutdown(self):
        for event in self.driver.hold.values():
            event.set()
        self.driver.hold.clear()
        self.assertTrue(self.runner.shutdown(timeout_s=WAIT_S))
        self.assertEqual(self.driver.overlaps, 0, "two driver calls overlapped")

    def connect(self):
        self.runner.pause_polling()  # tests that want polls resume it
        result = self.runner.connect("ADDR::1", source=Source.TEST)
        self.assertTrue(result.is_ok, result)
        self.driver.calls.clear()
        self.recorder.clear()

    def written(self, name):
        return [call[1] for call in self.driver.calls_of(f"set_{name}")]

    def in_background(self, func):
        box = {}
        thread = threading.Thread(target=lambda: box.setdefault("result", func()), daemon=True)
        thread.start()
        return thread, box


class RampTests(Case):
    def test_ramp_writes_equal_steps_inside_the_limits(self):
        self.connect()
        result = self.runner.set("bias", 1.0, source=Source.PANEL)
        self.assertIs(result.status, Status.OK, result)
        self.assertEqual(result.value, 1.0)
        written = self.written("bias")
        self.assertEqual(len(written), 10)
        self.assertEqual(written[-1], 1.0)
        steps = [b - a for a, b in zip([0.0] + written, written)]
        for step in steps:
            self.assertAlmostEqual(step, 0.1, places=9)
        self.assertTrue(all(-10.0 <= v <= 10.0 for v in written))
        progress = self.recorder.of(Progress)
        self.assertEqual([p.value for p in progress], written)
        self.assertEqual(progress[-1].fraction, 1.0)
        self.assertEqual(sorted(p.fraction for p in progress), [p.fraction for p in progress])
        changed = [e for e in self.recorder.of(ValueChanged) if e.name == "bias"]
        self.assertEqual([(e.value, e.source) for e in changed], [(1.0, "panel")])

    def test_ramp_starts_from_the_read_value(self):
        self.connect()
        self.driver.values["bias"] = 0.95
        result = self.runner.set("bias", 1.0, source=Source.PANEL)
        self.assertTrue(result.is_ok)
        self.assertEqual(self.driver.calls[0], ("get_bias",))
        self.assertEqual(self.written("bias"), [1.0])

    def test_target_outside_the_limit_writes_nothing(self):
        self.connect()
        result = self.runner.set("bias", 11.0, source=Source.PANEL)
        self.assertIs(result.status, Status.FAILED)
        self.assertTrue(result.reason.startswith("outside device limit"))
        self.assertEqual(self.driver.calls, [])

    def test_start_outside_the_limit_ramps_back_in(self):
        self.connect()
        self.driver.values["bias"] = 10.5  # instrument left outside the device limit
        result = self.runner.set("bias", 9.5, source=Source.PANEL)
        self.assertTrue(result.is_ok, result)
        written = self.written("bias")
        self.assertEqual(written[-1], 9.5)
        previous = 10.5
        for value in written:  # in steps, only toward the allowed range
            self.assertLess(value, previous)
            self.assertLessEqual(previous - value, 0.1 + 1e-9)
            previous = value
        self.assertTrue(any("outside its device limits" in e.message for e in self.recorder.of(LogEntry)))

    def test_start_outside_the_limit_never_moves_further_out(self):
        self.connect()
        self.driver.values["bias"] = 10.5
        result = self.runner.set("bias", 10.0, source=Source.PANEL)  # the limit itself
        self.assertTrue(result.is_ok, result)
        self.assertTrue(all(10.0 <= v < 10.5 for v in self.written("bias")))

    def test_safe_state_brings_a_device_outside_its_limits_back(self):
        self.connect()
        self.driver.values["bias"] = 10.3
        # Force stop is the path that writes safe values (a disconnect does not).
        safe = self.runner.force_stop(timeout_s=WAIT_S).safe.result(WAIT_S)
        self.assertTrue(safe.is_ok, safe)
        self.assertEqual(self.driver.values["bias"], 0.0)

    def test_int_ramp_has_no_repeated_steps(self):
        self.connect()
        result = self.runner.set("steps", 7, source=Source.PANEL)  # 2 per step
        self.assertTrue(result.is_ok, result)
        written = self.written("steps")
        self.assertEqual(written, [2, 4, 5, 7])
        self.assertTrue(all(isinstance(v, int) for v in written))
        self.assertEqual(len(set(written)), len(written))

    def test_slow_io_makes_the_ramp_slower_not_the_steps_larger(self):
        self.connect()
        self.driver.set_delay = 0.03  # three times the declared interval
        self.assertTrue(self.runner.set("bias", -0.5, source=Source.PANEL).is_ok)
        written = self.written("bias")
        self.assertEqual(len(written), 5)
        for a, b in zip([0.0] + written, written):
            self.assertAlmostEqual(a - b, 0.1, places=9)

    def test_long_ramp_is_not_timed_out_while_it_makes_progress(self):
        self.connect()
        # 50 steps of >= 10 ms, each well inside a 0.2 s timeout; the whole
        # ramp takes longer than the timeout.
        self.driver.set_delay = 0.005
        result = self.runner.set("bias", 5.0, source=Source.PANEL, timeout=0.2)
        self.assertIs(result.status, Status.OK, result)
        self.assertIs(self.runner.state, DeviceState.IDLE)

    def test_cancel_stops_the_ramp_and_reports_the_last_written_value(self):
        self.connect()
        future = self.runner.submit(Operation.set("bias", 4.0, source=Source.PANEL))
        self.recorder.wait_count(lambda e: isinstance(e, Progress), 3)
        self.runner.cancel("stopped from the panel")
        result = future.result(WAIT_S)
        self.assertIs(result.status, Status.CANCELLED)
        written = self.written("bias")
        self.assertLess(len(written), 40)
        self.assertEqual(result.value, written[-1])
        self.assertIn("stopped from the panel", result.reason)
        time.sleep(0.05)
        self.assertEqual(self.written("bias"), written, "a cancelled ramp wrote again")
        self.assertIs(self.runner.state, DeviceState.IDLE)  # last value known

    def test_a_ramp_after_a_cancel_runs_normally(self):
        self.connect()
        self.runner.cancel()
        self.assertTrue(self.runner.set("bias", 0.3, source=Source.PANEL).is_ok)

    def test_a_step_that_times_out_ends_the_ramp(self):
        self.connect()
        self.driver.fail_after["set_bias"] = 0
        hold = threading.Event()
        future = self.runner.submit(Operation.set("bias", 1.0, source=Source.PANEL, timeout=0.3))
        self.recorder.wait_count(lambda e: isinstance(e, Progress), 2)
        self.driver.entered["set_bias"] = threading.Event()
        self.driver.hold["set_bias"] = hold
        result = future.result(WAIT_S)
        self.assertIs(result.status, Status.TIMEOUT)
        self.assertIs(self.runner.state, DeviceState.UNKNOWN)
        count = len(self.written("bias"))
        hold.set()
        del self.driver.hold["set_bias"]
        time.sleep(0.1)
        self.assertEqual(len(self.written("bias")), count, "the ramp went on after its timeout")

    def test_driver_error_mid_ramp_names_the_last_written_value(self):
        self.connect()
        self.driver.fail["set_bias"] = OSError("bus error")
        self.driver.fail_after["set_bias"] = 2
        result = self.runner.set("bias", 1.0, source=Source.PANEL)
        self.assertIs(result.status, Status.FAILED)
        self.assertIn("ramp step 3", result.reason)
        self.assertIn("last written 0.2", result.reason)
        self.assertIs(self.runner.state, DeviceState.UNKNOWN)

    def test_set_many_refuses_a_ramped_parameter(self):
        self.connect()
        result = self.runner.set_many({"bias": 1.0}, source=Source.SCAN)
        self.assertIn("set_many does not ramp", result.reason)
        self.assertEqual(self.driver.calls, [])


class NamedRateTests(Case):
    device_class = NamedRateDevice

    def test_rate_is_read_from_the_named_parameter(self):
        self.connect()
        self.driver.values["rate"] = 20.0  # 0.2 per step
        self.assertTrue(self.runner.set("bias", 1.0, source=Source.PANEL).is_ok)
        self.assertEqual(len(self.written("bias")), 5)

    def test_a_rate_that_is_not_positive_writes_nothing(self):
        self.connect()
        for rate in (0.0, -1.0, float("nan")):
            self.driver.values["rate"] = rate
            result = self.runner.set("bias", 1.0, source=Source.PANEL)
            self.assertIs(result.status, Status.FAILED)
            self.assertIn("not a positive number", result.reason)
        self.assertEqual(self.written("bias"), [])


class ThresholdTests(Case):
    device_class = ThresholdDevice

    def test_a_move_within_the_threshold_is_one_write(self):
        self.connect()
        self.driver.values["level"] = 0.25
        result = self.runner.set("bias", 0.25, source=Source.SCAN)
        self.assertTrue(result.is_ok, result)
        self.assertEqual(self.written("bias"), [0.25])
        self.assertEqual(self.driver.calls[0], ("get_bias",))  # the start is read first

    def test_a_move_beyond_the_threshold_still_steps(self):
        self.connect()
        self.driver.values["level"] = 0.25
        self.assertTrue(self.runner.set("bias", 1.0, source=Source.PANEL).is_ok)
        self.assertEqual(len(self.written("bias")), 10)

    def test_the_threshold_is_measured_from_the_read_start(self):
        self.connect()
        self.driver.values["level"] = 0.25
        self.driver.values["bias"] = 2.0  # changed on the front panel
        self.assertTrue(self.runner.set("bias", 0.2, source=Source.SCAN).is_ok)
        self.assertEqual(len(self.written("bias")), 18)

    def test_zero_threshold_always_steps(self):
        self.connect()
        self.driver.values["level"] = 0.0
        self.assertTrue(self.runner.set("bias", 0.25, source=Source.PANEL).is_ok)
        self.assertEqual(len(self.written("bias")), 3)

    def test_a_negative_or_nan_threshold_writes_nothing(self):
        self.connect()
        for threshold in (-0.1, float("nan")):
            self.driver.values["level"] = threshold
            result = self.runner.set("bias", 0.1, source=Source.PANEL)
            self.assertIs(result.status, Status.FAILED)
            self.assertIn("ramp threshold", result.reason)
        self.assertEqual(self.written("bias"), [])


class FixedThresholdTests(Case):
    device_class = FixedThresholdDevice

    def test_a_numeric_threshold(self):
        self.connect()
        self.assertTrue(self.runner.set("bias", -0.25, source=Source.SCAN).is_ok)
        self.assertEqual(self.written("bias"), [-0.25])
        self.assertTrue(self.runner.set("bias", 0.25, source=Source.SCAN).is_ok)
        self.assertEqual(len(self.written("bias")), 1 + 5)


class ForceStopTests(Case):
    def test_force_stop_during_a_ramp(self):
        self.connect()
        future = self.runner.submit(Operation.set("bias", 4.0, source=Source.SCAN))
        self.recorder.wait_count(lambda e: isinstance(e, Progress), 3)
        report = self.runner.force_stop(timeout_s=WAIT_S)
        self.assertIsInstance(report, StopReport)
        self.assertTrue(report.hardware.is_ok)
        self.assertTrue(report.quiesced)
        self.assertEqual(self.driver.stop_calls, 1)
        result = future.result(WAIT_S)
        self.assertIs(result.status, Status.CANCELLED)
        self.assertEqual(report.stopped, {"bias": result.value})
        # Then the safe state: bias ramps back to 0, enabled goes False, and
        # every parameter is read again.
        safe = report.safe.result(WAIT_S)
        self.assertIs(safe.status, Status.OK, safe)
        self.assertEqual(self.driver.values["bias"], 0.0)
        self.assertFalse(self.driver.values["enabled"])
        self.assertIs(self.runner.state, DeviceState.IDLE)

    def test_stop_hardware_is_called_while_a_driver_call_is_in_progress(self):
        self.connect()
        self.driver.entered["read_spectrum"] = threading.Event()
        self.driver.hold["read_spectrum"] = threading.Event()  # stop() releases it
        future = self.runner.submit(Operation.get("spectrum", source=Source.SCAN))
        self.assertTrue(self.driver.entered["read_spectrum"].wait(WAIT_S))
        report = self.runner.force_stop(timeout_s=WAIT_S)
        self.assertIs(future.result(WAIT_S).status, Status.CANCELLED)
        self.assertEqual(self.driver.stop_calls, 1)
        self.assertTrue(report.quiesced)

    def test_slow_array_read_is_answered_at_once(self):
        self.connect()
        self.device.stop_hardware = lambda: None  # a stop that does not end the read
        self.driver.entered["read_spectrum"] = threading.Event()
        hold = self.driver.hold["read_spectrum"] = threading.Event()
        future = self.runner.submit(Operation.get("spectrum", source=Source.SCAN))
        self.assertTrue(self.driver.entered["read_spectrum"].wait(WAIT_S))
        report = self.runner.force_stop(timeout_s=0.1)
        self.assertTrue(future.done())
        self.assertIs(future.result().status, Status.CANCELLED)
        self.assertFalse(report.quiesced)
        hold.set()
        self.assertTrue(report.safe.result(WAIT_S).is_ok)

    def test_force_stop_drops_every_queued_operation(self):
        self.connect()
        self.driver.entered["read_spectrum"] = threading.Event()
        self.driver.hold["read_spectrum"] = threading.Event()
        blocker = self.runner.submit(Operation.get("spectrum", source=Source.PANEL))
        self.assertTrue(self.driver.entered["read_spectrum"].wait(WAIT_S))
        queued = [
            self.runner.submit(Operation.set("temperature", 10.0, source=Source.PANEL)),
            self.runner.submit(Operation.set("temperature", 20.0, source=Source.SCAN)),
            self.runner.submit(Operation.get("level", source=Source.POLL)),
        ]
        self.runner.force_stop(timeout_s=WAIT_S)
        for future in queued:
            result = future.result(WAIT_S)
            self.assertIs(result.status, Status.CANCELLED)
            self.assertIn("force stop", result.reason)
        self.assertEqual(self.written("temperature"), [])
        blocker.result(WAIT_S)

    def test_stop_hardware_failure_is_reported(self):
        self.connect()

        def broken():
            raise RuntimeError("no response")

        self.device.stop_hardware = broken
        report = self.runner.force_stop(timeout_s=WAIT_S)
        self.assertIs(report.hardware.status, Status.FAILED)
        self.assertIn("no response", report.hardware.reason)
        self.assertTrue(any(e.level == ERROR and "stop_hardware" in e.message for e in self.recorder.of(LogEntry)))
        report.safe.result(WAIT_S)

    def test_force_stop_while_disconnected_touches_nothing(self):
        report = self.runner.force_stop(timeout_s=WAIT_S)
        self.assertTrue(report.hardware.is_ok)
        self.assertIsNone(report.safe)
        self.assertEqual(self.driver.calls, [])

    def test_force_stop_from_the_runner_thread_is_refused(self):
        self.connect()
        box = {}

        def from_worker(device):
            try:
                box["runner"].force_stop()
            except RuntimeError as exc:
                box["error"] = exc
            return 0.0

        class Probe(RampDevice):
            probe = Parameter(float, get=from_worker)

        runner = box["runner"] = Runner(Probe(driver=Driver()), name="probe")
        try:
            self.assertTrue(runner.connect("A", source=Source.TEST).is_ok)
            self.assertIn("own thread", str(box["error"]))
        finally:
            runner.shutdown(WAIT_S)


class CancelQueuedTests(Case):
    def test_cancel_stops_a_ramp_still_waiting_in_the_queue(self):
        self.connect()
        self.driver.hold["get_level"] = threading.Event()
        self.driver.entered["get_level"] = threading.Event()
        reading = self.runner.submit(Operation.get("level", source=Source.PANEL))
        self.assertTrue(self.driver.entered["get_level"].wait(WAIT_S))
        ramp = self.runner.submit(Operation.set("bias", 2.0, source=Source.PANEL))
        self.runner.cancel("stopped from the panel")
        self.driver.hold["get_level"].set()
        reading.result(WAIT_S)
        result = ramp.result(WAIT_S)
        self.assertIs(result.status, Status.CANCELLED)
        self.assertEqual(self.written("bias"), [])


class HaltTests(Case):
    """``halt()``: the old core's force stop (scan Stop) for declarative
    devices. Outputs stay; scan writes are refused until the next scan
    boundary."""

    def test_halt_refuses_scan_writes_until_the_next_scan_boundary(self):
        self.connect()
        self.assertTrue(self.runner.begin_scan(WAIT_S))
        self.assertTrue(self.runner.set("enabled", False, source=Source.SCAN).is_ok)
        self.assertTrue(self.runner.halt().is_ok)
        self.assertTrue(self.runner.halted)
        refused = self.runner.set("enabled", True, source=Source.SCAN)
        self.assertIs(refused.status, Status.FAILED)
        self.assertIn("scan was stopped", refused.reason)
        self.assertTrue(self.runner.get("level", source=Source.SCAN).is_ok)  # reads stay allowed
        self.assertEqual(self.written("enabled"), [False])
        self.runner.end_scan()
        self.assertFalse(self.runner.halted)
        self.assertTrue(self.runner.set("enabled", True, source=Source.SCAN).is_ok)

    def test_halt_refuses_queue_and_router_writes_too(self):
        # Before phase 2 PR 13 these came through the facade as scan writes.
        self.connect()
        self.assertTrue(self.runner.halt().is_ok)
        for source in (Source.QUEUE, Source.ROUTER):
            with self.subTest(source=source):
                refused = self.runner.set("enabled", True, source=source)
                self.assertIs(refused.status, Status.FAILED)
                self.assertIn("scan was stopped", refused.reason)
        self.assertEqual(self.written("enabled"), [])
        self.assertTrue(self.runner.set("enabled", True, source=Source.PANEL).is_ok)

    def test_force_stop_latches_too(self):
        self.connect()
        self.runner.force_stop(timeout_s=WAIT_S).safe.result(WAIT_S)
        refused = self.runner.set("enabled", True, source=Source.SCAN)
        self.assertIs(refused.status, Status.FAILED)
        self.assertTrue(self.runner.set("enabled", True, source=Source.PANEL).is_ok)  # the operator may
        self.assertTrue(self.runner.begin_scan(WAIT_S))
        self.assertTrue(self.runner.set("enabled", False, source=Source.SCAN).is_ok)

    def test_halt_stops_a_ramp_and_keeps_the_outputs(self):
        self.connect()
        self.driver.values["enabled"] = True
        future = self.runner.submit(Operation.set("bias", 4.0, source=Source.SCAN))
        self.recorder.wait_count(lambda e: isinstance(e, Progress), 3)
        started = time.monotonic()
        self.assertTrue(self.runner.halt().is_ok)
        self.assertLess(time.monotonic() - started, 0.5)  # does not wait for the device
        result = future.result(WAIT_S)
        self.assertIs(result.status, Status.CANCELLED)
        self.assertEqual(self.driver.stop_calls, 1)
        stopped_at = self.driver.values["bias"]
        self.assertLess(stopped_at, 4.0)
        time.sleep(0.05)
        self.assertEqual(self.driver.values["bias"], stopped_at)  # no safe ramp to 0
        self.assertTrue(self.driver.values["enabled"])  # no safe value written
        self.assertEqual(self.written("enabled"), [])

    def test_halt_drops_queued_writes_but_not_reads(self):
        self.connect()
        self.driver.hold["get_level"] = threading.Event()
        self.driver.entered["get_level"] = threading.Event()
        blocker = self.runner.submit(Operation.get("level", source=Source.PANEL))
        self.assertTrue(self.driver.entered["get_level"].wait(WAIT_S))
        write = self.runner.submit(Operation.set("enabled", False, source=Source.PANEL))
        read = self.runner.submit(Operation.get("rate", source=Source.PANEL))
        self.runner.halt()
        self.assertIs(write.result(WAIT_S).status, Status.CANCELLED)
        self.driver.hold["get_level"].set()
        self.assertTrue(read.result(WAIT_S).is_ok)
        blocker.result(WAIT_S)
        self.assertEqual(self.written("enabled"), [])

    def test_halt_reports_a_stop_hardware_failure(self):
        self.connect()

        def broken():
            raise RuntimeError("no response")

        self.device.stop_hardware = broken
        result = self.runner.halt()
        self.assertIs(result.status, Status.FAILED)
        self.assertIn("no response", result.reason)

    def test_halt_while_disconnected_touches_nothing(self):
        self.assertTrue(self.runner.halt().is_ok)
        self.assertEqual(self.driver.calls, [])


class PollingTests(Case):
    def poll_reads(self):
        return len(self.driver.calls_of("get_level"))

    def test_polls_while_connected_at_poll_priority(self):
        self.connect()
        self.runner.resume_polling()
        self.recorder.wait_count(
            lambda e: isinstance(e, ValueChanged) and e.name == "level" and e.source == "poll", 3
        )

    def test_no_polls_while_disconnected(self):
        time.sleep(0.15)
        self.assertEqual(self.driver.calls, [])

    def test_a_busy_device_never_builds_a_poll_backlog(self):
        self.connect()
        self.driver.entered["read_spectrum"] = threading.Event()
        hold = self.driver.hold["read_spectrum"] = threading.Event()
        blocker = self.runner.submit(Operation.get("spectrum", source=Source.PANEL))
        self.assertTrue(self.driver.entered["read_spectrum"].wait(WAIT_S))
        self.runner.resume_polling()
        time.sleep(0.3)  # ten poll intervals while the worker is busy
        hold.set()
        blocker.result(WAIT_S)
        time.sleep(0.01)
        self.assertLessEqual(self.poll_reads(), 2)

    def test_pause_and_resume_nest(self):
        self.connect()  # paused once
        self.runner.pause_polling()
        self.runner.resume_polling()
        self.assertTrue(self.runner.polling_paused)
        time.sleep(0.1)
        self.assertEqual(self.poll_reads(), 0)
        self.runner.resume_polling()
        self.assertFalse(self.runner.polling_paused)
        self.runner.resume_polling()  # unmatched: ignored
        self.recorder.wait_for(lambda e: isinstance(e, ValueChanged) and e.name == "level")

    def test_a_scan_pauses_polling_and_announces_itself(self):
        self.connect()
        self.runner.resume_polling()
        self.assertTrue(self.runner.begin_scan())
        self.assertTrue(self.runner.begin_scan())  # idempotent
        self.assertTrue(self.runner.polling_paused)
        self.runner.resume_polling()  # cannot lift the scan's own pause
        self.assertTrue(self.runner.polling_paused)
        time.sleep(0.05)
        count = self.poll_reads()
        time.sleep(0.1)
        self.assertEqual(self.poll_reads(), count)
        self.runner.end_scan()
        self.runner.end_scan()
        self.assertFalse(self.runner.polling_paused)
        self.assertEqual([e.in_scan for e in self.recorder.of(ScanAdmission)], [True, False])
        self.recorder.wait_for(
            lambda e: isinstance(e, ValueChanged) and e.name == "level" and e.source == "poll"
        )

    def test_a_poll_that_keeps_failing_is_logged_once(self):
        self.connect()
        self.driver.fail["get_level"] = OSError("timeout on read")
        self.runner.resume_polling()
        time.sleep(0.25)
        failures = [e for e in self.recorder.of(LogEntry) if "get level" in e.message]
        self.assertGreaterEqual(self.poll_reads(), 3)
        self.assertEqual(len(failures), 1)


class SafeStateTests(Case):
    """Safe values are written only after a force stop. Disconnect and
    shutdown (program close) write none: the outputs stay exactly where they
    are (owner's rule of 2026-12-11)."""

    def test_disconnect_writes_no_safe_value(self):
        self.connect()
        self.driver.values["bias"] = 0.3
        result = self.runner.disconnect(source=Source.PANEL)
        self.assertIs(result.status, Status.OK, result)
        # The driver disconnect is the only driver call: nothing is written
        # and nothing is read on the way out.
        self.assertEqual(self.driver.calls, [("disconnect",)])
        self.assertEqual(self.driver.values["bias"], 0.3)  # declares safe=0.0
        self.assertTrue(self.driver.values["enabled"])  # declares safe=False
        self.assertIs(self.runner.state, DeviceState.DISCONNECTED)
        messages = [e.message for e in self.recorder.of(LogEntry)]
        self.assertIn("Disconnected", messages)
        self.assertFalse(any("safe" in m.lower() for m in messages), messages)

    def test_disconnect_does_not_depend_on_a_safe_value_write(self):
        # A setter that would fail is never called, so the disconnect is ok.
        self.connect()
        self.driver.fail["set_enabled"] = OSError("refused")
        result = self.runner.disconnect(source=Source.PANEL)
        self.assertIs(result.status, Status.OK, result)
        self.assertEqual(self.written("enabled"), [])
        self.assertTrue(self.driver.calls_of("disconnect"))
        self.assertIs(self.runner.state, DeviceState.DISCONNECTED)
        self.assertEqual([e for e in self.recorder.of(LogEntry) if e.level == ERROR], [])

    def test_disconnect_stops_a_running_ramp_and_keeps_the_value(self):
        self.connect()
        self.driver.values["enabled"] = True
        future = self.runner.submit(Operation.set("bias", 4.0, source=Source.PANEL))
        self.recorder.wait_count(lambda e: isinstance(e, Progress), 3)
        self.assertTrue(self.runner.disconnect(source=Source.PANEL).is_ok)
        result = future.result(WAIT_S)
        self.assertIs(result.status, Status.CANCELLED)
        # The ramp stopped part way and nothing moved the output afterwards.
        self.assertEqual(self.driver.values["bias"], result.value)
        self.assertGreater(result.value, 0.0)
        self.assertLess(result.value, 4.0)
        self.assertEqual(self.written("bias")[-1], result.value)
        self.assertEqual(self.written("enabled"), [])
        self.assertEqual(self.driver.calls[-1], ("disconnect",))

    def test_shutdown_writes_no_safe_value(self):
        self.connect()
        self.driver.values["bias"] = 3.0
        self.assertTrue(self.runner.shutdown(timeout_s=WAIT_S))
        self.assertEqual(self.driver.calls, [("disconnect",)])
        self.assertEqual(self.driver.values["bias"], 3.0)
        self.assertTrue(self.driver.values["enabled"])
        messages = [e.message for e in self.recorder.of(LogEntry)]
        self.assertFalse(any("safe" in m.lower() for m in messages), messages)

    def test_shutdown_waits_for_a_driver_disconnect_in_progress(self):
        # The bound is shorter than the driver's disconnect: shutdown still
        # waits for it, as it did before for a disconnect in progress.
        self.connect()
        self.driver.entered["disconnect"] = threading.Event()
        self.driver.hold["disconnect"] = threading.Event()
        thread, box = self.in_background(lambda: self.runner.shutdown(timeout_s=0.05))
        self.assertTrue(self.driver.entered["disconnect"].wait(WAIT_S))
        time.sleep(0.15)  # past the bound
        self.assertTrue(thread.is_alive())
        self.driver.hold["disconnect"].set()
        thread.join(WAIT_S)
        self.assertTrue(box["result"])
        self.assertEqual(self.written("bias"), [])
        self.assertEqual(self.written("enabled"), [])

    def test_a_safe_state_failure_leaves_state_unknown(self):
        self.connect()
        self.driver.fail["set_enabled"] = OSError("refused")
        report = self.runner.force_stop(timeout_s=WAIT_S)
        result = report.safe.result(WAIT_S)
        self.assertIs(result.status, Status.FAILED)
        self.assertIn("enabled", result.reason)
        self.assertIs(self.runner.state, DeviceState.UNKNOWN)

    def test_only_a_read_of_the_failed_parameter_clears_the_unknown_state(self):
        self.connect()
        self.driver.fail["set_enabled"] = OSError("refused")
        self.runner.force_stop(timeout_s=WAIT_S).safe.result(WAIT_S)
        self.assertTrue(self.runner.get("level", source=Source.PANEL).is_ok)  # unrelated read
        self.assertIs(self.runner.state, DeviceState.UNKNOWN)
        self.assertIn("enabled", self.recorder.of(StateChanged)[-1].reason)
        self.assertTrue(self.runner.get("enabled", source=Source.PANEL).is_ok)
        self.assertIs(self.runner.state, DeviceState.IDLE)

    def test_cancel_does_not_stop_the_safe_values_of_a_force_stop(self):
        self.connect()
        self.driver.values["bias"] = 1.0
        report = self.runner.force_stop(timeout_s=WAIT_S)
        self.recorder.wait_count(lambda e: isinstance(e, Progress) and e.name == "bias", 2)
        self.runner.cancel("stopped from the panel")
        result = report.safe.result(WAIT_S)
        self.assertTrue(result.is_ok, result)
        self.assertEqual(self.driver.values["bias"], 0.0)

    def test_a_disconnect_lets_a_running_safe_state_finish_and_adds_nothing(self):
        # Force stop is the one path that still writes safe values. A
        # disconnect that arrives while they are being written waits for
        # them and then only disconnects.
        self.connect()
        self.driver.values["bias"] = 1.0
        report = self.runner.force_stop(timeout_s=WAIT_S)
        self.recorder.wait_count(lambda e: isinstance(e, Progress) and e.name == "bias", 2)
        self.assertTrue(self.runner.disconnect(source=Source.PANEL).is_ok)
        self.assertTrue(report.safe.result(WAIT_S).is_ok)
        self.assertEqual(self.driver.values["bias"], 0.0)
        self.assertEqual(self.written("enabled"), [False])  # once, by the force stop
        self.assertEqual(self.driver.calls[-1], ("disconnect",))


class MultiCacheTests(Case):
    def hardware_reads(self):
        return len(self.driver.calls_of("read_xyr"))

    def test_x_y_r_in_sequence_is_one_hardware_read(self):
        self.connect()
        values = [self.runner.get(c, source=Source.SCAN).value for c in ("X", "Y", "R")]
        self.assertEqual(values, [0.1, 0.2, 0.3])
        self.assertEqual(self.hardware_reads(), 1)
        for _point in range(3):
            for c in ("X", "Y", "R"):
                self.runner.get(c, source=Source.SCAN)
        self.assertEqual(self.hardware_reads(), 4)

    def test_reading_a_served_component_again_reads_the_hardware(self):
        self.connect()
        self.runner.get("X", source=Source.SCAN)
        self.driver.xy = (1.0, 2.0, 3.0)
        self.assertEqual(self.runner.get("X", source=Source.SCAN).value, 1.0)
        self.assertEqual(self.hardware_reads(), 2)

    def test_sources_do_not_share_a_read(self):
        self.connect()
        self.runner.get("X", source=Source.PANEL)
        self.driver.xy = (1.0, 2.0, 3.0)
        self.assertEqual(self.runner.get("Y", source=Source.SCAN).value, 2.0)
        self.assertEqual(self.hardware_reads(), 2)

    def test_a_write_makes_the_cache_stale(self):
        self.connect()
        self.runner.get("X", source=Source.SCAN)
        self.runner.set("temperature", 10.0, source=Source.SCAN)
        self.runner.get("Y", source=Source.SCAN)
        self.assertEqual(self.hardware_reads(), 2)

    def test_whole_read_returns_every_component(self):
        self.connect()
        result = self.runner.get("outputs", source=Source.SCAN)
        self.assertEqual(result.value, {"X": 0.1, "Y": 0.2, "R": 0.3})
        self.runner.get("X", source=Source.SCAN)
        self.assertEqual(self.hardware_reads(), 2)


class MultiCacheAgeTests(Case):
    runner_options = {"multi_cache_age_s": 0.05}

    def test_cache_age_is_bounded(self):
        self.connect()
        self.runner.get("X", source=Source.SCAN)
        time.sleep(0.1)
        self.runner.get("Y", source=Source.SCAN)
        self.assertEqual(len(self.driver.calls_of("read_xyr")), 2)


class StableTests(Case):
    def test_stable_around_the_last_written_value(self):
        self.connect()
        self.runner.set("temperature", 10.0, source=Source.SCAN)
        self.driver.temperatures = [14.0, 12.0, 10.8, 10.3]  # then 10.0 for good
        result = self.runner.wait_stable("temperature", source=Source.SCAN)
        self.assertIs(result.status, Status.OK, result)
        self.assertEqual(result.value, 10.0)
        self.assertEqual(self.driver.temperatures, [])

    def test_explicit_target(self):
        self.connect()
        self.driver.values["temperature"] = 4.2
        result = self.runner.wait_stable("temperature", source=Source.SCAN, target=4.0)
        self.assertIs(result.status, Status.OK)

    def test_without_a_target_the_readings_must_agree(self):
        self.connect()
        self.driver.temperatures = [300.0, 290.0, 280.0]
        self.driver.values["temperature"] = 270.0
        result = self.runner.wait_stable("temperature", source=Source.SCAN)
        self.assertIs(result.status, Status.OK)
        self.assertEqual(result.value, 270.0)

    def test_times_out_when_the_readout_never_settles(self):
        self.connect()
        self.runner.set("temperature", 10.0, source=Source.SCAN)
        self.driver.values["temperature"] = 20.0
        started = time.monotonic()
        result = self.runner.wait_stable("temperature", source=Source.SCAN, timeout=0.3)
        self.assertIs(result.status, Status.TIMEOUT)
        self.assertIn("not stable", result.reason)
        self.assertLess(time.monotonic() - started, 2.0)
        self.assertIs(self.runner.state, DeviceState.IDLE)  # not a device fault

    def test_cancel_ends_the_wait(self):
        self.connect()
        self.runner.set("temperature", 10.0, source=Source.SCAN)
        self.driver.values["temperature"] = 20.0
        thread, box = self.in_background(
            lambda: self.runner.wait_stable("temperature", source=Source.SCAN)
        )
        time.sleep(0.1)
        self.runner.cancel("user stop")
        thread.join(WAIT_S)
        self.assertIs(box["result"].status, Status.CANCELLED)
        self.assertEqual(box["result"].value, 20.0)

    def test_a_failed_read_ends_the_wait(self):
        self.connect()
        self.driver.fail["get_temperature"] = OSError("gone")
        result = self.runner.wait_stable("temperature", source=Source.SCAN, target=1.0)
        self.assertIs(result.status, Status.FAILED)

    def test_needs_a_stable_declaration(self):
        self.connect()
        result = self.runner.wait_stable("bias", source=Source.SCAN)
        self.assertIs(result.status, Status.FAILED)
        self.assertIn("declares no Stable", result.reason)


if __name__ == "__main__":
    unittest.main()
