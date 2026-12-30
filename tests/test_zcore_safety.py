"""The safety gate, the write audit log and the count of skipped points
(ADR 006 section 9; phase 2 PR 16). Qt-free, no device."""

import itertools
import math
import random
import tempfile
import threading
import unittest
from pathlib import Path

import numpy as np

from zcore.channels import (
    ChannelId,
    ChannelSpec,
    Origin,
    WriteSource,
    WriteStatus,
)
from zcore.channels.artificial import ArtificialChannelPair, artificial_provider
from zcore.channels.providers import LegacyProvider
from zcore.channels.service import ChannelService
from zcore.channels.shift_compensation.logic import SOURCE_GROUP, TARGET_GROUP
from zcore.channels.skip_count import count_skipped_points
from zcore.channels.virtual import VirtualProvider
from zcore.safety import AuditLog, SafetyGate

nan = math.nan


def old_check(limits, device, name, value):
    """The scan-range check of ``MainWindow.write_info`` that the gate
    replaced: True when the value was refused."""
    bounds = limits.get((device, name))
    if bounds is None:
        return False
    low, high = bounds
    value = float(value)
    return value < low or value > high


class GateTests(unittest.TestCase):
    CHECKED = [source for source in WriteSource if source is not WriteSource.PANEL]

    def _gate(self, **limits):
        return SafetyGate(lambda: {("dev", name): bounds for name, bounds in limits.items()})

    def _spec(self, limits=None, name="a", unit=None):
        return ChannelSpec(ChannelId("dev", name), limits=limits, unit=unit)

    def test_every_source_limit_and_value(self):
        cases = {
            # (device limit, scan limit): refused values, allowed values
            (None, None): ([], [-1e9, 0.0, 1e9]),
            ((-2.0, 2.0), None): ([-2.1, 2.1], [-2.0, 0.0, 2.0]),
            (None, (-1.0, 1.0)): ([-1.1, 1.1], [-1.0, 1.0]),
            ((-2.0, 2.0), (-1.0, 1.0)): ([1.5, 2.5], [1.0]),
            ((-1.0, 1.0), (-2.0, 2.0)): ([1.5, 2.5], [1.0]),  # the narrower one applies
            ((None, 1.0), None): ([1.1], [-1e9, 1.0]),
        }
        for ((device, scan), (refused, allowed)), source in itertools.product(cases.items(), self.CHECKED):
            gate = self._gate(**({} if scan is None else {"a": scan}))
            for value, expected in [(v, True) for v in refused] + [(v, False) for v in allowed]:
                with self.subTest(device=device, scan=scan, source=source, value=value):
                    result = gate.check(self._spec(device), value, source)
                    self.assertEqual(result is not None, expected)
                    if result is not None:
                        self.assertIs(result.status, WriteStatus.REFUSED)
                        self.assertIs(result.source, source)

    def test_a_panel_passes_the_device_limit_but_not_the_scan_limit(self):
        gate = self._gate(a=(-1.0, 1.0))
        self.assertIsNone(gate.check(self._spec((-2.0, 2.0)), 1.5, WriteSource.PANEL))
        self.assertIsNotNone(gate.check(self._spec((-2.0, 2.0)), 2.5, WriteSource.PANEL))

    def test_the_device_limit_is_named_first_with_its_unit(self):
        gate = self._gate(a=(-1.0, 1.0))
        spec = self._spec((-2.0, 2.0), unit="V")
        self.assertEqual(
            gate.check(spec, 3.0, WriteSource.SCAN).reason,
            "outside device limit: 3.0 not in [-2.0, 2.0] V",
        )
        self.assertTrue(gate.check(spec, 1.5, WriteSource.SCAN).reason.startswith("outside scan limit"))

    def test_non_finite_values_are_refused_with_and_without_limits(self):
        for value, source in itertools.product((nan, math.inf, -math.inf), WriteSource):
            with self.subTest(value=value, source=source):
                result = self._gate().check(self._spec(), value, source)
                self.assertEqual(result.reason, "non-finite value")

    def test_a_value_that_is_no_number_passes_only_without_a_limit(self):
        self.assertIsNone(self._gate().check(self._spec(), "10 mV", WriteSource.QUEUE))
        self.assertTrue(self._gate(a=(0, 1)).check(self._spec(), "10 mV", WriteSource.QUEUE).refused)

    def test_same_answer_as_the_old_check_for_random_scan_writes(self):
        rng = random.Random(16)
        for _ in range(5000):
            low, high = sorted(rng.uniform(-5, 5) for _ in range(2))
            limits = {("dev", "a"): (low, high)} if rng.random() < 0.8 else {}
            if rng.random() < 0.2:
                limits = {("dev", "a"): (-math.inf, high)}
            value = rng.choice([rng.uniform(-6, 6), low, high, np.float64(low), 0])
            gate = SafetyGate(lambda limits=limits: limits)
            spec = self._spec()
            expected = old_check(limits, "dev", "a", value)
            self.assertEqual(gate.check(spec, value, WriteSource.SCAN) is not None, expected)
            self.assertEqual(bool(gate.refused(spec, [value], WriteSource.SCAN)[0]), expected)


class Lab:
    """Two gates and a stage behind a real channel service."""

    def __init__(self, scan_limits=None, audit=None):
        self.scan_limits = {} if scan_limits is None else scan_limits
        self.values = {}
        self.log = []
        setters = {
            "g": {name: self._setter(f"g_{name}") for name in ("x", "y")},
            "stage": {"angle": self._setter("stage_angle")},
        }
        getters = {"g": {name: lambda full=f"g_{name}": self.values.get(full, 0.0) for name in ("x", "y")}}
        self.service = ChannelService(
            LegacyProvider(lambda: setters, lambda: getters),
            gate=SafetyGate(lambda: self.scan_limits),
            audit=audit,
            log=lambda level, message: self.log.append((level, message)),
        )

    def _setter(self, full):
        def write(value):
            if value == 666:
                raise OSError("no answer")
            self.values[full] = value

        return write

    def add_pair(self, limit=1.0):
        """x = (n + E) / 2, y = (n - E) / 2."""
        self.pair = ArtificialChannelPair(
            write_channel=None,
            read_channel=self.service.read,
            original_channel_x_name="g_x",
            original_channel_y_name="g_y",
            original_channel_x_limits=(-limit, limit),
            original_channel_y_limits=(-limit, limit),
            resolve_device_label=lambda _channel: "g",
        )
        self.pair.RAMP_INTER_STEP_DELAY_S = 0.0
        self.service.add_provider(artificial_provider(lambda: [self.pair]))
        return self.pair


class ServiceReportTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.audit = AuditLog(Path(folder.name) / "new" / "folder")
        self.lab = Lab({("g", "x"): (-1.0, 1.0)}, audit=self.audit)
        self.service = self.lab.service

    def _lines(self):
        if not self.audit.path.exists():
            return []
        return [line.split("\t")[1:] for line in self.audit.path.read_text(encoding="utf-8").splitlines()]

    def test_scan_writes_are_recorded_only_when_refused(self):
        self.service.write("g_x", 0.5, scan_point=True)
        self.service.write("g_x", 0.5)
        self.service.write("g_x", nan, scan_point=True)
        self.assertEqual(self._lines(), [])
        self.service.write("g_x", 2.0, scan_point=True)
        self.assertEqual(
            self._lines(),
            [["scan", "g_x", "2.0", "refused", "outside scan limit: 2.0 not in [-1.0, 1.0]"]],
        )

    def test_every_other_write_is_recorded_with_its_outcome(self):
        self.service.write("g_x", 0.5, WriteSource.QUEUE)
        self.service.write("g_x", -4, WriteSource.ROUTER)
        with self.assertRaises(OSError):
            self.service.write("g_y", 666, WriteSource.WINDOW)
        self.assertEqual(
            self._lines(),
            [
                ["queue", "g_x", "0.5", "written", ""],
                ["router", "g_x", "-4", "refused", "outside scan limit: -4.0 not in [-1.0, 1.0]"],
                ["window", "g_y", "666", "error", "OSError: no answer"],
            ],
        )

    def test_a_virtual_write_is_one_line_that_names_the_refusing_channel(self):
        self.lab.add_pair()
        self.lab.scan_limits[("g", "x")] = (-0.1, 0.1)
        self.service.write("artificial_channel_n", 0.1, WriteSource.QUEUE)
        self.service.write("artificial_channel_n", 0.5, WriteSource.QUEUE)
        lines = self._lines()
        self.assertEqual([line[3] for line in lines], ["written", "refused"])
        self.assertIn("(channel 'g_x', value", lines[1][4])

    def test_a_missing_scan_range_is_named_once_per_channel(self):
        for _ in range(3):
            self.service.write("g_x", 0.0, WriteSource.QUEUE)
            self.service.write("g_y", 0.0, WriteSource.QUEUE)
            self.service.write("stage_angle", 0.0, WriteSource.SCAN)
        self.assertEqual(
            self.lab.log,
            [
                (
                    "WARNING",
                    "[ScanRange] No scan range is set for g_y; queue writes there are not range-checked.",
                )
            ],
        )

    def test_refusal_asks_without_writing(self):
        self.assertIn("outside scan limit", self.service.refusal("g_x", 2.0, WriteSource.ROUTER))
        self.assertIsNone(self.service.refusal("g_x", 1.0, WriteSource.ROUTER))
        self.assertEqual((self.lab.values, self._lines()), ({}, []))


class AuditLogTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.folder = Path(folder.name)

    def test_lines_from_several_threads_stay_whole(self):
        log = AuditLog(self.folder)
        threads = [
            threading.Thread(target=lambda n=n: [log.record("queue", f"c{n}", i, "written") for i in range(50)])
            for n in range(4)
        ]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        lines = log.path.read_text(encoding="utf-8").splitlines()
        self.assertEqual(len(lines), 200)
        self.assertEqual({len(line.split("\t")) for line in lines}, {6})

    def test_a_text_value_cannot_break_the_line(self):
        log = AuditLog(self.folder)
        log.record("router", "a", "one\ttwo\nthree", "refused", "bad\nvalue")
        (line,) = log.path.read_text(encoding="utf-8").splitlines()
        self.assertEqual(len(line.split("\t")), 6)

    def test_a_full_log_is_kept_once_and_a_new_one_begun(self):
        log = AuditLog(self.folder, max_bytes=100)
        for index in range(6):
            log.record("queue", "channel", index, "written")
        self.assertEqual(
            sorted(path.name for path in self.folder.iterdir()),
            ["zmeter_writes.log", "zmeter_writes.old.log"],
        )

    def test_an_unwritable_file_is_reported_once_and_never_raises(self):
        blocked = self.folder / "file"
        blocked.write_text("")
        problems = []
        log = AuditLog(blocked, on_error=problems.append)
        log.record("queue", "a", 1, "written")
        log.record("queue", "a", 2, "written")
        self.assertEqual(len(problems), 1)
        self.assertIn("cannot be written", problems[0])


class SkipCountTests(unittest.TestCase):
    def setUp(self):
        self.lab = Lab({("g", "x"): (-1.0, 1.0)})
        self.service = self.lab.service

    def _count(self, *levels):
        return [
            (count.channel, count.skipped, count.total)
            for count in count_skipped_points(
                self.service, [(names, np.array(rows, dtype=float)) for names, rows in levels]
            )
        ]

    def _scan(self, *levels):
        """What the scan engine's writes give for the same sweep: the refused
        writes per channel, a pair split over two levels counted where it is
        complete."""
        refused = {}
        order = range(len(levels) - 1, -1, -1)

        def run(depth):
            if depth == len(levels):
                return
            names, rows = levels[order[depth]]
            for values in zip(*rows):
                payload = {name: value for name, value in zip(names, values) if not math.isnan(value)}
                results = self.service.write_many({"all": payload}, scan_point=True) if payload else []
                last = depth == len(levels) - 1
                if last:
                    for result in results:
                        refused[result.channel] = refused.get(result.channel, 0) + result.refused
                run(depth + 1)

        self.service.scan_boundary()
        run(0)
        return refused

    def test_points_of_one_level_and_repeats_by_the_levels_above(self):
        inner = (["g_x"], [[-2.0, 0.0, 1.0, 1.5, nan]])
        self.assertEqual(self._count(inner), [("g_x", 2, 4)])
        outer = (["g_y"], [[0.0, 5.0, 9.0]])
        self.assertEqual(self._count(inner, outer), [("g_x", 6, 12)])
        self.assertEqual(self._count(outer, inner), [("g_x", 2, 4)])

    def test_nothing_to_report(self):
        self.assertEqual(self._count((["g_x", "none", "gone_channel"], [[0.0], [9.0], [9.0]])), [])

    def test_the_first_setter_with_a_value_wins(self):
        self.assertEqual(self._count((["g_x", "g_x"], [[0.0, nan], [5.0, 5.0]])), [("g_x", 1, 2)])

    def test_the_text_names_the_range(self):
        (count,) = count_skipped_points(self.service, [(["g_x"], np.array([[3.0, 0.0]]))])
        self.assertEqual(count.text(), "g_x: 1 of 2 points, outside scan limit [-1, 1]")

    def test_compensated_sources_count_and_targets_do_not(self):
        for group in (SOURCE_GROUP, TARGET_GROUP):
            channel = type("Channel", (), {})()
            channel.spec = ChannelSpec(ChannelId(group, "g_x"), origin=Origin.VIRTUAL)
            channel.depends_on = ("g_x",)
            self.service.add_provider(VirtualProvider(group, lambda channel=channel: {"g_x": channel}))
        self.assertEqual(
            self._count(([f"{SOURCE_GROUP}_g_x", f"{TARGET_GROUP}_g_x"], [[0.0, 2.0], [0.0, 2.0]])),
            [(f"{SOURCE_GROUP}_g_x", 1, 2)],
        )

    def test_artificial_pair_agrees_with_the_writes_of_a_scan(self):
        n, e = "artificial_channel_n", "artificial_channel_E"
        axis = [float(value) for value in np.linspace(-1.5, 1.5, 7)]
        cases = {
            "both in one level": [([n, e], [axis, axis[::-1]])],
            "both, on the limits": [([n, e], [[2.0, 0.0, 2.1, -2.0], [0.0, 2.0, 0.0, 0.0]])],
            "split over two levels": [([e], [axis]), ([n], [axis])],
            "only one swept": [([n], [[-2.5, -2.0, 0.0, 2.0, 2.5]])],
            "a kept value": [([n, e], [[1.5, nan, nan], [0.0, 0.4, 1.0]])],
            "with a scan range": [([e, "g_y"], [axis, [nan] * 7]), ([n], [axis])],
        }
        for label, levels in cases.items():
            with self.subTest(label):
                lab = self.lab = Lab({("g", "x"): (-0.6, 0.6)} if "scan range" in label else {})
                self.service = lab.service
                lab.add_pair()
                counted = sum(skipped for _channel, skipped, _total in self._count(*levels))
                self.assertGreater(counted, 0)
                refused = max(self._scan(*levels).values())
                if "scan range" in label:
                    # The ramp away from a refused target passes refused
                    # values too, which the count before the scan leaves out.
                    self.assertLessEqual(counted, refused)
                else:
                    self.assertEqual(counted, refused)


if __name__ == "__main__":
    unittest.main()
