"""Qt-free tests of virtual channels (phase 2 PR 14, ADR 006 section 7): the
context, the order of a batch by dependency, and the artificial channel over
two fake physical channels."""

import io
import threading
import time
import unittest
from contextlib import redirect_stdout

import numpy as np

from core.scan_logic import ScanLogic
from zcore.channels import ChannelId, ChannelSpec, Origin, WriteSource, WriteStatus
from zcore.channels.artificial import (
    ArtificialChannelPair,
    ArtificialStateChanged,
    ArtificialTargetChanged,
    artificial_provider,
)
from zcore.channels.providers import LegacyProvider
from zcore.channels.service import ChannelService, dependency_phases
from zcore.channels.skip_count import count_skipped_points
from zcore.channels.virtual import UndeclaredDependencyError, VirtualProvider
from zcore.safety import SafetyGate
from zcore.events import LogEntry


class Lab:
    """Two gates on two devices and a counter, behind a real service."""

    def __init__(self, scan_limits=None):
        self.values = {"gate1_V": 0.0, "gate2_V": 0.0, "stage_x": 0.0}
        self.writes = []
        self.reads = []
        self._lock = threading.Lock()
        devices = ("gate1", "gate2", "stage")
        names = {name: name.split("_") for name in self.values}
        setters = {device: {} for device in devices}
        getters = {device: {} for device in devices}
        for full, (device, name) in names.items():
            setters[device][name] = lambda value, full=full: self._write(full, value)
            getters[device][name] = lambda full=full: self._read(full)
        self.service = ChannelService(
            LegacyProvider(lambda: setters, lambda: getters),
            gate=SafetyGate(lambda: scan_limits or {}),
        )

    def _write(self, full, value):
        with self._lock:
            self.values[full] = float(value)
            self.writes.append((full, float(value)))

    def _read(self, full):
        with self._lock:
            self.reads.append(full)
            return self.values[full]


class ArtificialLab(Lab):
    """n = V1 + V2 and E = V1 - V2 with both gates limited to [-1, 1]."""

    def __init__(self, scan_limits=None, should_abort=None):
        super().__init__(scan_limits)
        self.pair = ArtificialChannelPair(
            write_channel=lambda value, name: self.service.write(name, value, WriteSource.WINDOW),
            read_channel=self.service.read,
            original_channel_x_name="gate1_V",
            original_channel_y_name="gate2_V",
            original_channel_x_limits=(-1.0, 1.0),
            original_channel_y_limits=(-1.0, 1.0),
            should_abort_ramp=should_abort,
        )
        self.pair.RAMP_INTER_STEP_DELAY_S = 0.0
        self.events = []
        self.pair.events.subscribe(self.events.append)
        self.service.add_provider(artificial_provider(lambda: [self.pair]))

    def write(self, name, value, **options):
        with redirect_stdout(io.StringIO()):
            return self.service.write(f"artificial_channel_{name}", value, **options)

    def scan(self, levels):
        logic = ScanLogic(channels=self.service)
        errors = []
        logic.sig_scan_error.connect(errors.append)
        logic.initialize_scan_data({"levels": levels})
        with redirect_stdout(io.StringIO()):
            logic.scan()
        return logic, errors


def level(setters, values, getters):
    return {
        "setters": {f"setter{i}": {"channel": name} for i, name in enumerate(setters)},
        "getters": list(getters),
        "setting_array": np.atleast_2d(np.array(values, dtype=float)),
        "settle_time": 0.0,
        "start_wait_time": 0.0,
        "manual_set_before": [],
        "manual_set_after": [],
    }


N, E = "artificial_channel_n", "artificial_channel_E"


class ArtificialChannelTests(unittest.TestCase):
    def make(self, **options):
        lab = ArtificialLab(**options)
        self.addCleanup(lab.service.close)
        return lab

    def test_transform_both_ways(self):
        pair = self.make().pair
        for v1, v2 in ((0.0, 0.0), (0.3, -0.8), (1.0, 1.0)):
            n, e = pair._original_to_artificial_coordinate(v1, v2)
            self.assertAlmostEqual(n, v1 + v2)
            self.assertAlmostEqual(e, v1 - v2)
            np.testing.assert_allclose(pair._artificial_to_original_coordinate(n, e), (v1, v2), atol=1e-12)

    def test_a_write_ramps_the_original_channels_through_the_service(self):
        lab = self.make()
        result = lab.write("n", 0.2, source=WriteSource.QUEUE)
        self.assertTrue(result.written)
        self.assertIs(result.source, WriteSource.QUEUE)
        # Step 0.04 on n is 0.02 on each gate. The first ramp starts at a
        # reading, which is not written back; the next one at the last target.
        steps = [value for name, value in lab.writes if name == "gate1_V"]
        np.testing.assert_allclose(steps, [0.02, 0.04, 0.06, 0.08, 0.1], atol=1e-12)
        lab.writes.clear()
        lab.write("n", 0.24, source=WriteSource.QUEUE)
        steps = [value for name, value in lab.writes if name == "gate1_V"]
        np.testing.assert_allclose(steps, [0.1, 0.12], atol=1e-12)
        self.assertEqual(lab.service.record.latest_write("gate1_V").value, lab.values["gate1_V"])
        self.assertEqual(lab.service.record.latest_write(N).value, 0.24)

    def test_reading_calculates_back_from_the_original_channels(self):
        lab = self.make()
        lab.write("n", 0.4)
        lab.reads.clear()
        self.assertAlmostEqual(lab.service.read(N), 0.4)
        self.assertAlmostEqual(lab.service.read(E), 0.0)
        self.assertEqual(lab.reads, ["gate1_V", "gate2_V"])
        lab.values["gate1_V"] = 0.5  # the front panel
        self.assertAlmostEqual(lab.service.read(N), 0.7)
        self.assertAlmostEqual(lab.service.read(E), 0.3)

    def test_a_target_outside_the_original_limits_is_refused(self):
        lab = self.make()
        result = lab.write("n", 2.5)
        self.assertIs(result.status, WriteStatus.REFUSED)
        self.assertTrue(result.refused_by_virtual)
        self.assertEqual(result.reason, "refused by the artificial channel: original_limit_exceeded")
        self.assertEqual(lab.writes, [])
        self.assertIsNone(lab.service.record.latest(N))

    def test_an_aborted_ramp_is_aborted_and_keeps_the_last_waypoint(self):
        checks = []

        def should_abort():
            checks.append(1)
            return len(checks) == 3

        lab = self.make(should_abort=should_abort)
        result = lab.write("n", 0.4)
        self.assertIs(result.status, WriteStatus.ABORTED)
        self.assertAlmostEqual(lab.values["gate1_V"], 0.04)
        self.assertAlmostEqual(lab.service.read(N), 0.08)

    def test_a_scan_range_on_an_original_channel_refuses_the_artificial_write(self):
        lab = self.make(scan_limits={("gate1", "V"): (-0.05, 0.05)})
        result = lab.write("n", 0.4, source=WriteSource.QUEUE)
        self.assertTrue(result.refused)
        self.assertFalse(result.refused_by_virtual)
        self.assertRegex(result.reason, r"^outside scan limit: .*channel 'gate1_V'")
        self.assertLessEqual(max(v for name, v in lab.writes if name == "gate1_V"), 0.05)
        self.assertIsNone(lab.service.record.latest(N))

    def test_events(self):
        lab = self.make()
        lab.write("n", 0.04)
        lab.write("n", 9.0)
        kinds = [type(event) for event in lab.events]
        self.assertEqual(kinds[0], ArtificialTargetChanged)
        self.assertEqual(lab.events[0].target, {"n": 0.04, "E": 0.0})
        self.assertIn(ArtificialStateChanged, kinds)
        warnings = [e for e in lab.events if isinstance(e, LogEntry) and e.level == "warning"]
        self.assertEqual(len(warnings), 1)

    def test_a_rename_is_seen_at_the_next_call(self):
        lab = self.make()
        with redirect_stdout(io.StringIO()):
            lab.pair.apply_configuration(
                "gate1_V", "gate2_V", "sum", "diff",
                lab.pair.default_coordinate_pairs, (-1.0, 1.0), (-1.0, 1.0),
            )
        self.assertTrue(lab.write("sum", 0.2).written)
        with self.assertRaisesRegex(KeyError, "Variable 'n' not found in equipment 'artificial_channel'"):
            lab.write("n", 0.2)
        self.assertEqual(
            lab.service.coupled_groups(),
            (frozenset({ChannelId("artificial_channel", "sum"), ChannelId("artificial_channel", "diff")}),),
        )

    # --- in a scan ------------------------------------------------------

    def test_pair_in_one_level_counts_as_one_target(self):
        """n = 1.5 is refused with the old E = -1, and reached with the new
        E = 0; the point is measured. The last point is outside the limits."""
        lab = self.make()
        logic, errors = lab.scan(
            {"level0": level([N, E], [[0.5, 1.5, 1.5], [-1.0, 0.0, 1.5]], ["gate1_V", "gate2_V"])}
        )
        self.assertEqual(errors, [])
        data = logic.level_data_arrays[0]
        np.testing.assert_allclose(data[0], [-0.25, 0.75, np.nan], atol=1e-12)
        np.testing.assert_allclose(data[1], [0.75, 0.75, np.nan], atol=1e-12)

    def test_pair_split_over_two_levels_is_completed_at_the_lower_one(self):
        lab = self.make()
        logic, _errors = lab.scan(
            {
                "level0": level([N], [1.9, 0.4, 0.0], ["gate1_V", "gate2_V"]),
                "level1": level([E], [0.0, 1.8], [E]),
            }
        )
        inner = logic.level_data_arrays[0]
        np.testing.assert_allclose(inner[0][0], [0.95, 0.2, 0.0], atol=1e-12)
        # E = 1.8 needs |n| <= 0.2: only the last inner point is reachable.
        np.testing.assert_allclose(inner[0][1], [np.nan, np.nan, 0.9], atol=1e-12)
        np.testing.assert_allclose(inner[1][1], [np.nan, np.nan, -0.9], atol=1e-12)

    def test_an_incomplete_pair_stays_nan_where_the_lower_level_writes_nothing(self):
        """E is refused at the outer level; an inner point that leaves n alone
        (NaN) is not at the scan's E, so it is not measured."""
        lab = self.make()
        with redirect_stdout(io.StringIO()):
            lab.write("n", 1.5)
        logic, _errors = lab.scan(
            {
                "level0": level([N], [np.nan, 0.0, np.nan], ["gate1_V"]),
                "level1": level([E], [1.8], [E]),
            }
        )
        np.testing.assert_allclose(logic.level_data_arrays[0][0][0], [np.nan, 0.9, 0.9], atol=1e-12)

    def test_a_refused_last_inner_point_leaves_the_next_outer_points(self):
        lab = self.make()
        logic, _errors = lab.scan(
            {
                "level0": level([N], [0.0, 3.0], ["gate1_V"]),
                "level1": level(["stage_x"], [1.0, 2.0], ["stage_x"]),
            }
        )
        np.testing.assert_allclose(logic.level_data_arrays[1][0], [1.0, 2.0])
        np.testing.assert_allclose(logic.level_data_arrays[0][0], [[0.0, np.nan]] * 2, atol=1e-12)


    def test_the_end_report_counts_the_points_the_question_before_the_scan_counted(self):
        """The points of the artificial pair, which are NaN in the data."""
        plain = level(["stage_x"], [1.0, 2.0], ["stage_x"])
        cases = {
            "both in one level": (
                {"level0": level([N, E], [[0.0, 1.0, 2.5, 0.5], [0.0, 0.0, 0.0, 2.5]], ["gate1_V"])},
                2,
            ),
            "split over neighbouring levels": (
                {"level0": level([N], [0.0, 1.5], ["gate1_V"]), "level1": level([E], [0.0, 1.0], [E])},
                1,
            ),
            "split with a plain level between": (
                {
                    "level0": level([N], [0.0, 2.5], ["gate1_V"]),
                    "level1": plain,
                    "level2": level([E], [0.0, 2.5], [E]),
                },
                6,
            ),
        }
        for label, (levels, expected) in cases.items():
            with self.subTest(label):
                lab = self.make()
                (count,) = count_skipped_points(
                    lab.service,
                    [
                        ([setter["channel"] for setter in item["setters"].values()], item["setting_array"])
                        for item in levels.values()
                    ],
                )
                logic, errors = lab.scan(levels)
                self.assertEqual(errors, [])
                self.assertEqual(count.skipped, expected)
                self.assertEqual(
                    {name: refused.count for name, refused in logic.refused_points.items()},
                    {f"{E} and {N}": expected},
                )
                self.assertEqual(np.isnan(logic.level_data_arrays[0][0]).sum(), expected)


class _Sum:
    """A virtual channel that writes half its value to each of two channels."""

    spec = ChannelSpec(ChannelId("virtual", "sum"), origin=Origin.VIRTUAL)
    depends_on = ("gate1_V", "gate2_V")

    def read(self, ctx):
        return ctx.read("gate1_V") + ctx.read("gate2_V")

    def write(self, value, ctx):
        for name in self.depends_on:
            ctx.write(name, value / 2)
        return ctx.ok()


class VirtualContextTests(unittest.TestCase):
    def setUp(self):
        self.lab = Lab(scan_limits={("gate2", "V"): (0.0, 1.0)})
        self.addCleanup(self.lab.service.close)
        self.channel = _Sum()
        self.lab.service.add_provider(VirtualProvider("virtual", lambda: {"sum": self.channel}))

    def test_reads_and_writes_go_through_the_service(self):
        self.assertTrue(self.lab.service.write("virtual_sum", 1.0).written)
        self.assertEqual(self.lab.service.read("virtual_sum"), 1.0)
        self.assertEqual(self.lab.service.record.latest_reading("gate1_V").value, 0.5)

    def test_a_refused_dependency_write_refuses_the_virtual_write(self):
        result = self.lab.service.write("virtual_sum", 4.0, WriteSource.ROUTER)
        self.assertIs(result.status, WriteStatus.REFUSED)
        self.assertEqual((result.channel, result.value), ("virtual_sum", 4.0))
        self.assertIn("channel 'gate2_V', value 2.0", result.reason)

    def test_an_undeclared_channel_is_an_error(self):
        self.channel.read = lambda ctx: ctx.read("stage_x")
        with self.assertRaisesRegex(UndeclaredDependencyError, "'virtual_sum' uses 'stage_x'"):
            self.lab.service.read("virtual_sum")
        self.assertEqual(self.lab.reads, [])

    def test_depends_on_and_specs(self):
        service = self.lab.service
        self.assertEqual(service.depends_on("virtual_sum"), ("gate1_V", "gate2_V"))
        self.assertEqual(service.depends_on("gate1_V"), ())
        self.assertEqual(service.depends_on("no_such_channel"), ())
        self.assertIn("virtual", service.devices())

    def test_a_batch_writes_the_virtual_channel_after_what_it_depends_on(self):
        order = []
        original_write = self.lab._write
        self.lab._write = lambda full, value: (order.append(full), original_write(full, value))
        self.lab.service.write_many({"virtual": {"virtual_sum": 1.0}, "gate1": {"gate1_V": 0.3}})
        self.assertEqual(order[0], "gate1_V")
        self.assertEqual(self.lab.values["gate1_V"], 0.5)


class _Uses:
    """A virtual channel that writes and reads every channel it uses."""

    def __init__(self, device, name, *uses):
        self.spec = ChannelSpec(ChannelId(device, name), origin=Origin.VIRTUAL)
        self.depends_on = uses

    def read(self, ctx):
        return sum(ctx.read(name) for name in self.depends_on)

    def write(self, value, ctx):
        for name in self.depends_on:
            ctx.write(name, value)
        return ctx.ok()


class SharedDeviceTests(unittest.TestCase):
    """Old-style drivers are not made for two threads: groups of one point
    that use the same device never run at the same time."""

    def setUp(self):
        self.lab = Lab()
        self.addCleanup(self.lab.service.close)
        for channel in (
            _Uses("first", "pair", "gate1_V", "gate2_V"),
            _Uses("second", "direct", "gate2_V"),
            _Uses("second", "nested", "first_pair"),
            _Uses("second", "other", "stage_x"),
        ):
            self.add(channel)
        self.busy, self.overlaps = set(), []
        for name in ("_write", "_read"):
            setattr(self.lab, name, self.watched(getattr(self.lab, name)))

    def add(self, channel):
        device = channel.spec.id.device
        channels = self.channels = getattr(self, "channels", {})
        if device not in channels:
            channels[device] = {}
            self.lab.service.add_provider(VirtualProvider(device, lambda: channels[device]))
        channels[device][channel.spec.id.name] = channel

    def watched(self, call):
        def run(full, *args):
            device = full.split("_")[0]
            if device in self.busy:
                self.overlaps.append(full)
            self.busy.add(device)
            time.sleep(0.005)
            self.busy.discard(device)
            return call(full, *args)

        return run

    def write(self, *channels):
        batches = {}
        for value, channel in enumerate(channels, start=1):
            batches.setdefault(channel.split("_")[0], {})[channel] = float(value)
        self.lab.writes.clear()
        self.lab.service.write_many(batches)
        self.assertEqual(self.overlaps, [])
        return self.lab.writes

    def test_a_device_behind_another_virtual_channel(self):
        """As a compensated source on an artificial channel, with a plain
        write to a device of the pair."""
        writes = self.write("second_nested", "gate1_V")
        self.assertEqual(writes, [("gate1_V", 2.0), ("gate1_V", 1.0), ("gate2_V", 1.0)])

    def test_two_virtual_groups_on_one_device(self):
        """As a compensated target on a device of the artificial pair: the
        artificial channel is written first, whatever the batch order."""
        expected = [("gate1_V", 2.0), ("gate2_V", 2.0), ("gate2_V", 1.0)]
        self.assertEqual(self.write("second_direct", "first_pair"), expected)

    def test_virtual_groups_on_different_devices_run_together(self):
        service = self.lab.service
        batches = {"second": {"second_other": 1.0}, "first": {"first_pair": 1.0}, "gate1": {"gate1_V": 1.0}}
        self.assertEqual([list(phase) for phase in service._phases(batches)], [["second", "gate1"], ["first"]])

    def test_reads_do_not_overlap_either(self):
        values = self.lab.service.read_many(
            {"second": ["second_nested", "second_direct"], "first": ["first_pair"], "gate2": ["gate2_V"]}
        )
        self.assertEqual(len(values), 4)
        self.assertEqual(self.overlaps, [])


class DependencyPhaseTests(unittest.TestCase):
    def phases(self, dependencies):
        batches = dict.fromkeys(dependencies, ())
        return [list(phase) for phase in dependency_phases(batches, dependencies)]

    def test_groups_without_dependencies_run_together(self):
        self.assertEqual(self.phases({"a": set(), "b": set()}), [["a", "b"]])
        self.assertEqual(self.phases({}), [])

    def test_a_chain_runs_in_order(self):
        self.assertEqual(
            self.phases({"c": {"b"}, "b": {"a"}, "a": set(), "d": set()}),
            [["a", "d"], ["b"], ["c"]],
        )

    def test_a_circle_is_cut(self):
        phases = self.phases({"a": {"b"}, "b": {"a"}})
        self.assertEqual(sorted(group for phase in phases for group in phase), ["a", "b"])


if __name__ == "__main__":
    unittest.main()
