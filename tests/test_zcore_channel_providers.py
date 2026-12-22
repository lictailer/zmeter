"""Qt-free tests of phase 2 PR 13 (ADR 006): the Runner provider, the system
device, provider selection by device, and the grouped calls of one scan point
on the session pool. Fake runners and callables only; no device."""

import threading
import time
import unittest
from concurrent.futures import Future

from devices.sim_device.sim_device import SimDevice
from zcore.channels import Access, ChannelId, ChannelKind, Origin, WriteSource, WriteStatus
from zcore.channels.providers import LegacyProvider, RunnerProvider
from zcore.channels.service import ChannelIOError, ChannelService
from zcore.channels.system import COUNT_PAUSE_S, SystemDevice
from zcore.results import DeviceOperationError, Result, Status
from zcore.runner import Kind, Priority, Source

LIMIT_REASON = "outside device limit: 20.0 is not within [-10.0, 10.0] V"


class FakeRunner:
    """Answers every operation with ``answer(operation)`` at once."""

    def __init__(self, name="sim", answer=None):
        self.name = name
        self.halted = False
        self.device = SimDevice.__new__(SimDevice)
        self.submitted = []
        self._answer = answer or (lambda operation: Result.ok(operation.value))

    def submit(self, operation, priority):
        self.submitted.append((operation, priority))
        future = Future()
        future.set_result(self._answer(operation))
        return future


def runner_provider(runner):
    setters = {"sim": {"channel_A": None, "ramp_channel_A": None}}
    getters = {"sim": {"channel_A": None, "temperature": None}}
    return RunnerProvider(lambda: {"sim": runner}, lambda: setters, lambda: getters)


def service_with(runner):
    """A service whose legacy maps list ``sim`` (the facade's catalog) and a
    plain ``dev``, with the Runner provider serving ``sim``."""
    calls = []
    setters = {
        "sim": {"channel_A": lambda value: calls.append(("legacy", value))},
        "dev": {"x": lambda value: calls.append(("dev_x", value))},
    }
    getters = {"sim": {"channel_A": lambda: calls.append("legacy read")}, "dev": {"y": lambda: 2.0}}
    service = ChannelService(LegacyProvider(lambda: setters, lambda: getters))
    service.add_provider(
        RunnerProvider(lambda: {"sim": runner}, lambda: setters, lambda: getters)
    )
    return service, calls


class RunnerProviderTests(unittest.TestCase):
    def test_write_submits_a_set_with_the_runner_source_at_scan_priority(self):
        runner = FakeRunner()
        provider = runner_provider(runner)
        for source, expected in (
            (WriteSource.SCAN, Source.SCAN),
            (WriteSource.QUEUE, Source.QUEUE),
            (WriteSource.ROUTER, Source.ROUTER),
            (WriteSource.PANEL, Source.PANEL),
        ):
            self.assertTrue(provider.write("sim", "channel_A", 0.5, "sim_channel_A", source))
            operation, priority = runner.submitted[-1]
            self.assertIs(operation.kind, Kind.SET)
            self.assertEqual((operation.name, operation.value), ("channel_A", 0.5))
            self.assertIs(operation.source, expected)
            self.assertIs(priority, Priority.SCAN)

    def test_bench_source_has_no_runner_source_yet(self):
        with self.assertRaises(ValueError):
            runner_provider(FakeRunner()).write("sim", "channel_A", 0.5, "sim_channel_A", WriteSource.BENCH)

    def test_failed_write_raises_with_the_facade_text(self):
        runner = FakeRunner(answer=lambda operation: Result.failed(LIMIT_REASON))
        with self.assertRaises(DeviceOperationError) as caught:
            runner_provider(runner).write("sim", "channel_A", 20.0, "sim_channel_A")
        self.assertEqual(str(caught.exception), f"sim: set channel_A=20.0 failed: {LIMIT_REASON}")
        self.assertIs(caught.exception.status, Status.FAILED)

    def test_write_halted_by_a_scan_stop_is_not_an_error(self):
        runner = FakeRunner(answer=lambda operation: Result.cancelled(0.2, "halted"))
        provider = runner_provider(runner)
        with self.assertRaises(DeviceOperationError):
            provider.write("sim", "ramp_channel_A", 1.0, "sim_ramp_channel_A")
        runner.halted = True
        self.assertTrue(provider.write("sim", "ramp_channel_A", 1.0, "sim_ramp_channel_A"))

    def test_names_outside_the_scan_catalog_keep_the_old_error(self):
        runner = FakeRunner()
        provider = runner_provider(runner)
        with self.assertRaisesRegex(KeyError, "Variable 'gain' not found in equipment 'sim'"):
            provider.write("sim", "gain", 10, "sim_gain")
        with self.assertRaisesRegex(KeyError, "Variable 'channel_B' not found in equipment 'sim'"):
            provider.read("sim", "channel_B", "sim_channel_B")
        self.assertEqual(runner.submitted, [])

    def test_read_returns_the_value_or_raises(self):
        provider = runner_provider(FakeRunner(answer=lambda operation: Result.ok(4.2)))
        self.assertEqual(provider.read("sim", "temperature", "sim_temperature"), 4.2)
        failing = runner_provider(FakeRunner(answer=lambda operation: Result.timeout("no answer")))
        with self.assertRaisesRegex(DeviceOperationError, "sim: get temperature timeout: no answer"):
            failing.read("sim", "temperature", "sim_temperature")

    def test_specs_come_from_the_declaration(self):
        specs = {spec.id.full: spec for spec in runner_provider(FakeRunner()).specs()}
        channel_a = specs["sim_channel_A"]
        self.assertIs(channel_a.access, Access.READ_WRITE)
        self.assertEqual((channel_a.unit, channel_a.limits), ("V", (-10.0, 10.0)))
        self.assertIs(channel_a.origin, Origin.PHYSICAL)
        self.assertIs(specs["sim_random_channel"].access, Access.READ)
        self.assertIsNone(specs["sim_random_channel"].limits)
        self.assertIs(specs["sim_spectrum"].kind, ChannelKind.ARRAY)
        self.assertEqual(specs["sim_spectrum"].unit, "counts")


class ServiceWithRunnerTests(unittest.TestCase):
    def test_runner_devices_bypass_the_legacy_callables(self):
        runner = FakeRunner()
        service, calls = service_with(runner)
        self.assertTrue(service.write("sim_channel_A", 0.5, WriteSource.QUEUE).written)
        self.assertIs(runner.submitted[-1][0].source, Source.QUEUE)
        self.assertTrue(service.write("dev_x", 1.0).written)
        self.assertEqual(calls, [("dev_x", 1.0)])
        self.assertEqual(service.record.latest_write("sim_channel_A").value, 0.5)

    def test_device_limit_refusal_of_a_sweep_point_is_a_refused_result(self):
        runner = FakeRunner(answer=lambda operation: Result.failed(LIMIT_REASON))
        service, _calls = service_with(runner)
        result = service.write(ChannelId("sim", "channel_A"), 20.0, scan_point=True)
        self.assertIs(result.status, WriteStatus.REFUSED)
        self.assertEqual(result.reason, LIMIT_REASON)
        self.assertTrue(service.consume_scan_limit_refusal())
        self.assertIsNone(service.record.latest_write("sim_channel_A"))

    def test_other_device_refusals_still_raise(self):
        runner = FakeRunner(answer=lambda operation: Result.failed(LIMIT_REASON))
        service, _calls = service_with(runner)
        # Not a sweep point (write_info, a queue or router write): an error, as before.
        with self.assertRaises(DeviceOperationError):
            service.write("sim_channel_A", 20.0, WriteSource.QUEUE)
        self.assertFalse(service.consume_scan_limit_refusal())
        invalid = FakeRunner(answer=lambda operation: Result.failed("invalid value: 'x' is not a number"))
        service, _calls = service_with(invalid)
        with self.assertRaises(DeviceOperationError):
            service.write(ChannelId("sim", "channel_A"), "x", scan_point=True)


    def test_device_rejection_inside_a_compound_write_stays_an_error(self):
        # Shift Compensation writes its physical channels with write_info
        # (not a sweep point); a rejection there must not become a refused
        # compensated sweep point.
        runner = FakeRunner(answer=lambda operation: Result.failed(LIMIT_REASON))
        service, _calls = service_with(runner)

        def compensated(value):
            service.write("sim_channel_A", value)  # the inner write, as write_info

        service._provider._setters()["compensated_target"] = {"sim_channel_A": compensated}
        with self.assertRaises(DeviceOperationError):
            service.write(ChannelId("compensated_target", "sim_channel_A"), 20.0, scan_point=True)
        self.assertFalse(service.consume_scan_limit_refusal())

    def test_guard_wraps_every_runner_call(self):
        runner = FakeRunner(answer=lambda operation: Result.ok(1.0))
        guarded = []

        def guard(device, call):
            guarded.append(device)
            return call()

        setters = {"sim": {"channel_A": None}}
        provider = RunnerProvider(lambda: {"sim": runner}, lambda: setters, lambda: setters, guard=guard)
        provider.write("sim", "channel_A", 0.5, "sim_channel_A")
        provider.read("sim", "channel_A", "sim_channel_A")
        self.assertEqual(guarded, ["sim", "sim"])

        def closed(device, call):
            raise RuntimeError(f"{device} is unavailable")

        refused = RunnerProvider(lambda: {"sim": runner}, lambda: setters, lambda: setters, guard=closed)
        before = len(runner.submitted)
        with self.assertRaisesRegex(RuntimeError, "unavailable"):
            refused.write("sim", "channel_A", 0.5, "sim_channel_A")
        self.assertEqual(len(runner.submitted), before)


class ArtificialProviderNameTests(unittest.TestCase):
    def test_names_that_are_not_artificial_channels_keep_the_old_error(self):
        from zcore.channels.providers import ArtificialScanProvider

        class Logic:
            artificial_channels = ("n", "E")

            def set_channel_value(self, name, value, is_scan_write=False):
                raise AssertionError("not reached")

            read_channel_value = set_channel_value

        provider = ArtificialScanProvider(Logic())
        with self.assertRaisesRegex(KeyError, "Variable 'nidaq_AO0' not found in equipment 'artificial_channel'"):
            provider.write_point("nidaq_AO0", 1.0, WriteSource.SCAN)
        with self.assertRaisesRegex(KeyError, "Variable 'x' not found in equipment 'artificial_channel'"):
            provider.read_point("x")


class SystemDeviceTests(unittest.TestCase):
    def setUp(self):
        self.sleeps = []
        self.pings = []
        self.system = SystemDevice(self.pings.append, sleep=self.sleeps.append)
        self.service = ChannelService(LegacyProvider(lambda: {"default": self.system.setters()}, dict))
        self.service.add_provider(self.system)

    def test_wait_count_and_slack(self):
        self.assertTrue(self.service.write("default_wait", 0.25).written)
        self.assertTrue(self.service.write("default_count", 3).written)
        self.assertTrue(self.service.write("default_slack_notification", 1.0).written)
        self.assertEqual(self.sleeps, [0.25, COUNT_PAUSE_S])
        self.assertEqual(self.pings, [1.0])

    def test_catalog_callables_reach_the_same_device(self):
        self.system.setters()["wait"](0.5)
        self.assertEqual(self.sleeps, [0.5])

    def test_unknown_names_and_reads_keep_the_old_error(self):
        with self.assertRaisesRegex(KeyError, "Variable 'nap' not found in equipment 'default'"):
            self.system.write("default", "nap", 1.0, "default_nap")
        with self.assertRaisesRegex(KeyError, "Variable 'wait' not found in equipment 'default'"):
            self.system.read("default", "wait", "default_wait")

    def test_specs(self):
        specs = self.system.specs()
        self.assertEqual([spec.id.full for spec in specs], ["default_wait", "default_count", "default_slack_notification"])
        self.assertTrue(all(spec.access is Access.WRITE and spec.origin is Origin.VIRTUAL for spec in specs))


class _Devices:
    """Legacy maps over plain functions that log ``(event, channel, thread)``."""

    def __init__(self, devices=("a", "b", "c")):
        self.events = []
        self.lock = threading.Lock()
        self.before_write = {}
        self.setters = {device: {"x": self._setter(device, "x"), "y": self._setter(device, "y")} for device in devices}
        self.getters = {device: {"x": self._getter(device, "x"), "y": self._getter(device, "y")} for device in devices}

    def _log(self, event):
        with self.lock:
            self.events.append(event)

    def _setter(self, device, name):
        def write(value):
            hook = self.before_write.get(f"{device}_{name}")
            if hook is not None:
                hook(value)
            self._log(("write", f"{device}_{name}", threading.current_thread().name))

        return write

    def _getter(self, device, name):
        def read():
            self._log(("read", f"{device}_{name}", threading.current_thread().name))
            return f"{device}_{name}"

        return read

    def service(self):
        return ChannelService(LegacyProvider(lambda: self.setters, lambda: self.getters))


def _barrier_hook(barrier):
    def hook(_value):
        barrier.wait(timeout=5)

    return hook


class GroupedCallTests(unittest.TestCase):
    def test_devices_run_in_parallel_on_the_session_pool(self):
        devices = _Devices()
        barrier = threading.Barrier(2)
        devices.before_write["a_x"] = _barrier_hook(barrier)
        devices.before_write["b_x"] = _barrier_hook(barrier)
        service = devices.service()
        # a_x and b_x wait for each other: this only finishes when they run at once.
        results = service.write_many({"a": {"a_x": 1.0, "a_y": 2.0}, "b": {"b_x": 3.0}})
        self.assertEqual([result.channel for result in results], ["a_x", "a_y", "b_x"])
        threads = {name for _event, _channel, name in devices.events}
        self.assertTrue(all(name.startswith("zmeter-channels") for name in threads))
        pool = service._pool
        devices.before_write.clear()
        service.write_many({"a": {"a_x": 1.0}})
        self.assertIs(service._pool, pool)
        service.close()

    def test_channels_of_one_device_in_order_and_later_phases_after(self):
        devices = _Devices()
        service = devices.service()
        service.write_many(
            {"c": {"c_x": 0.0}, "a": {"a_y": 1.0, "a_x": 2.0}, "b": {"b_x": 3.0}},
            later_phases=(("c",), ("b",)),
        )
        channels = [channel for _event, channel, _name in devices.events]
        self.assertLess(channels.index("a_y"), channels.index("a_x"))
        self.assertEqual(channels[-2:], ["c_x", "b_x"])
        service.close()

    def test_read_many_merges_values_and_runs_later_phase_after(self):
        devices = _Devices()
        service = devices.service()
        values = service.read_many({"b": ["b_x"], "a": ["a_y", "a_x"]}, later_phases=(("b",),))
        self.assertEqual(values, {"b_x": "b_x", "a_y": "a_y", "a_x": "a_x"})
        self.assertEqual([channel for _event, channel, _name in devices.events], ["a_y", "a_x", "b_x"])
        service.close()

    def test_first_error_in_submission_order_after_the_phase_finishes(self):
        devices = _Devices()
        finished = threading.Event()

        def slow_failure(_value):
            time.sleep(0.05)
            raise RuntimeError("first device failed")

        def late_success(_value):
            time.sleep(0.1)
            finished.set()

        devices.before_write["a_x"] = slow_failure
        devices.before_write["b_x"] = lambda _value: (_ for _ in ()).throw(ValueError("second"))
        devices.before_write["c_x"] = late_success
        service = devices.service()
        with self.assertRaises(ChannelIOError) as caught:
            service.write_many({"a": {"a_x": 0.2}, "b": {"b_x": 1.0}, "c": {"c_x": 2.0}})
        error = caught.exception
        self.assertTrue(finished.is_set())
        self.assertEqual((error.operation, error.channel, error.value), ("write", "a_x", 0.2))
        self.assertIsInstance(error.cause, RuntimeError)
        self.assertEqual([result.channel for result in error.results], ["c_x"])
        service.close()

    def test_read_error_names_the_channel(self):
        devices = _Devices()
        devices.getters["a"]["y"] = lambda: (_ for _ in ()).throw(OSError("timeout"))
        service = devices.service()
        with self.assertRaises(ChannelIOError) as caught:
            service.read_many({"a": ["a_x", "a_y"]})
        self.assertEqual((caught.exception.channel, caught.exception.value), ("a_y", None))
        self.assertIsInstance(caught.exception.cause, OSError)
        service.close()

    def test_aborted_write_stops_the_rest_of_its_device(self):
        devices = _Devices()
        service = devices.service()

        class Abort:
            device = "artificial_channel"

            def write_point(self, name, value, source):
                return __import__("zcore.channels", fromlist=["WriteResult"]).WriteResult.aborted(
                    f"artificial_channel_{name}", value, "stopped", source
                )

        service._artificial = Abort()
        results = service.write_many(
            {
                "artificial_channel": {
                    ChannelId("artificial_channel", "n"): 1.0,
                    ChannelId("artificial_channel", "E"): 2.0,
                },
                "a": {"a_x": 1.0},
            },
            scan_point=True,
        )
        self.assertEqual(
            [(result.channel, result.status) for result in results],
            [("artificial_channel_n", WriteStatus.ABORTED), ("a_x", WriteStatus.WRITTEN)],
        )
        service.close()

    def test_closed_service_refuses_grouped_calls(self):
        service = _Devices().service()
        service.close()
        with self.assertRaisesRegex(RuntimeError, "closed"):
            service.write_many({"a": {"a_x": 1.0}})


if __name__ == "__main__":
    unittest.main()
