"""The center of an artificial channel, linear and polar (phase 2 U8): from the
config, from a write, and from an autoposition run in a scan. No hardware."""

import json
import math
import os
import tempfile
import unittest
from contextlib import nullcontext
from dataclasses import replace
from types import SimpleNamespace
from unittest import mock

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
os.environ.setdefault("MPLCONFIGDIR", tempfile.mkdtemp(prefix="zmeter-center-mpl-"))

import numpy as np
from PyQt6 import QtWidgets

from core.artificial_channels_window import ArtificialChannelsWindow
from core.artificial_map import linear_lines, polar_lines
from core.device_command_router import DeviceCommandRouter
from core.measurement_io import Channel
from core.scan_logic import ScanLogic
from devices.auto_position.position_engine import MapSettings, PositionSettings
from devices.auto_position.position_logic import AutoPositionLogic
from tests.fake_channel_host import FakeChannelHost, FakeDevice
from tests.test_artificial_channel_set import level
from zcore.channels.results import WriteSource
from zcore.channels.session_channels import SessionChannels
from zcore.channels.skip_count import count_skipped_points

N, E = "artificial_channel_n", "artificial_channel_E"
ALONG, ACROSS = "artificial_channel_along", "artificial_channel_across"
LINEAR, POLAR = "Linear", "Polar"


class FakeAutoPosition(FakeDevice):
    """Each ``position`` write moves the two outputs to the next of ``finds``,
    as the scans and the last move of a run do, and sets the center."""

    def __init__(self, case):
        super().__init__(controls=("position",), readouts=("y",))
        self.case, self.finds, self.outputs, self.target = case, [], ("a_A", "b_A"), ""

    def discover(self):
        return {"position": self.run_once}, {"y": lambda: 0.0}

    def center_target(self):
        return self.target

    def run_once(self, _value):
        router, write = self.case.router, self.case.channels.service.write
        if self.target:
            router.prepare_center(self.target, self.outputs)
        point = dict(zip(self.outputs, self.finds.pop(0)))
        for output in self.outputs:
            write(output, -1.0, WriteSource.ROUTER)
        for output, value in point.items():
            write(output, value, WriteSource.ROUTER)
        if self.target:
            router.set_center(self.target, point, "autopos")


class CenterCase(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])

    def setUp(self):
        self.devices = {name: FakeDevice() for name in ("a", "b", "c")}
        self.finder = self.devices["autopos"] = FakeAutoPosition(self)
        self.host = FakeChannelHost(self.devices)
        self.channels = SessionChannels(self.host)
        self.addCleanup(self.channels.close)
        self.router = DeviceCommandRouter(self.channels, lambda: nullcontext(SimpleNamespace(generation=1)))
        self.set = self.channels.artificial
        self.linear = self.set.entries[0].channel
        self.polar = self.channels.change_artificial(lambda: self.set.create("polar")).channel
        outputs = {"original_channels": {"x": "a_A", "y": "b_A"}}
        limits = {"original_channel_limits": {"x": [-10.0, 10.0], "y": [-10.0, 10.0]}}
        for channel in (self.linear, self.polar):
            channel.RAMP_INTER_STEP_DELAY_S = 0.0
            config = {**channel.to_config(), "readbacks": {}, **outputs, **limits}
            self.channels.change_artificial(lambda: channel.apply_config(config))

    def write(self, channel, value):
        return self.channels.service.write(channel, value, WriteSource.QUEUE)

    def outputs(self):
        return tuple(self.devices[name].values.get("A", 0.0) for name in "ab")

    def assert_outputs(self, x, y):
        for found, wanted in zip(self.outputs(), (x, y)):
            self.assertAlmostEqual(found, wanted, places=9)


class LinearCenterTests(CenterCase):
    """Default map: a = (n + E) / 2 and b = (n - E) / 2 around the center."""

    def test_the_pairs_give_the_center(self):
        pairs = [[[0.5, -0.25], [0, 0]], [[1.5, -0.25], [1, 1]], [[0.5, 0.75], [1, -1]]]
        self.linear.apply_config({**self.linear.to_config(), "coordinate_pairs": pairs})
        self.assertAlmostEqual(self.linear.center[0], 0.5)
        self.assertAlmostEqual(self.linear.center[1], -0.25)
        self.linear.move({"n": 0.0, "E": 0.0})
        self.assert_outputs(0.5, -0.25)

    def test_another_center_moves_the_pairs_and_the_file_has_both(self):
        self.linear.place_center((0.5, -0.25))
        self.assertEqual(self.linear.coordinate_pairs[1], ((1.5, -0.25), (1.0, 1.0)))
        self.assertEqual(self.linear.outputs_at({"n": 1.0, "E": 0.0}), (1.0, 0.25))
        self.assertEqual(self.linear.values_at((1.0, 0.25)), {"n": 1.0, "E": 0.0})
        self.assertEqual(self.linear.artificial_channel_limits["n"], (-20.25, 19.75))
        saved = json.loads(json.dumps(self.linear.to_config()))
        self.assertEqual(saved["center"], {"x": 0.5, "y": -0.25})
        self.assertEqual(saved["equations"]["inverse_x"], "a_A=0.5*n+0.5*E+0.5")
        self.linear.place_center((0.0, 0.0))
        self.linear.apply_config(saved)
        self.assertEqual(self.linear.to_config(), saved)

    def test_the_count_before_a_scan_uses_the_center(self):
        self.linear.place_center((9.0, 0.0))
        refused, originals = self.linear.preview({"n": np.array([0.0, 1.0, 2.0, 4.0]), "E": np.zeros(4)})
        self.assertEqual(refused.tolist(), [False, False, False, True])
        self.assertEqual(originals["a_A"].tolist(), [9.0, 9.5, 10.0, 11.0])

    def test_a_draft_moves_nothing_and_changes_nothing(self):
        before = self.linear.to_config()
        draft = self.linear.draft(before)
        draft.place_center((1.0, 1.0))
        draft.move({"n": 1.0, "E": 0.0})
        self.assertEqual((self.outputs(), self.linear.to_config()), ((0.0, 0.0), before))


class RunTests(CenterCase):
    def run_autoposition(self, *find, target=LINEAR):
        self.finder.target, self.finder.finds = target, [find]
        self.finder.run_once(1)

    def test_the_point_found_is_0_0(self):
        for name, channel in ((LINEAR, self.linear), (POLAR, self.polar)):
            with self.subTest(name):
                self.run_autoposition(1.0, 2.0, target=name)
                self.assertEqual(channel.center, (1.0, 2.0))
                first, second = channel.movers[:2]
                self.assertEqual(channel.read_channel_value(first), 0.0)
                self.assertEqual(channel.state[first], 0.0)
                channel.move({**dict.fromkeys(channel.movers, 0.0), first: 1.0})
                channel.move(dict.fromkeys(channel.movers, 0.0))
                self.assert_outputs(1.0, 2.0)
                self.assertEqual(channel.read_channel_value(second), 0.0)

    def test_only_the_chosen_channel_gets_the_center(self):
        self.run_autoposition(1.0, 2.0, target=POLAR)
        self.assertEqual((self.linear.center, self.polar.center), ((0.0, 0.0), (1.0, 2.0)))
        self.run_autoposition(3.0, 2.0, target="")
        self.assertEqual(self.polar.center, (1.0, 2.0))

    def test_a_value_set_before_the_run_stays(self):
        self.linear.move({"n": 1.0, "E": 2.0})
        self.run_autoposition(1.0, 2.0)
        self.write(N, 0.0)  # E = 2 around the new center
        self.assert_outputs(2.0, 1.0)

    def test_a_value_that_something_else_changed_before_the_run_does_not(self):
        self.linear.move({"n": 1.0, "E": 2.0})
        self.write("a_A", 5.0)
        self.run_autoposition(1.0, 2.0)
        self.write(N, 1.0)
        self.assert_outputs(1.5, 2.5)

    def test_the_move_after_a_run_starts_at_the_point_found(self):
        self.linear.move({"n": 4.0, "E": 0.0})
        self.run_autoposition(1.0, 1.0)
        seen = []
        with mock.patch.object(
            self.linear, "_write_original_channel_pair", side_effect=lambda x, y, ctx: seen.append((x, y))
        ):
            self.write(N, 4.0)
        self.assertEqual(seen[-1], (3.0, 3.0))
        self.assertGreater(len(seen), 5)
        self.assertLess(seen[0][0], 1.5)

    def test_refused_choices(self):
        check = self.router.check_center
        check(LINEAR, ("b_A", "a_A"))  # the names count, not their order
        with self.assertRaisesRegex(ValueError, "no artificial channel named 'gone'"):
            check("gone", ("a_A", "b_A"))
        with self.assertRaisesRegex(ValueError, "Both must move the same two outputs"):
            check(LINEAR, ("a_A", "c_A"))
        logic = self.channels.compensation
        mapping = logic.add_mapping()
        logic.set_points(mapping.mapping_id, [0.0, 1.0, 2.0], [0.0, 0.0, 0.0])
        logic.update_mapping(
            mapping.mapping_id, source_set="c_A", source_read="c_A", target_set="a_A", target_read="a_A"
        )
        logic.fit(mapping.mapping_id, model="polynomial", options={"degree": 1})
        self.channels.change_compensation(lambda: logic.activate(mapping.mapping_id))
        with self.assertRaisesRegex(ValueError, "Use compensated_target_a_A both in 'Linear' and in autoposition"):
            check(LINEAR, ("a_A", "b_A"))

    def test_x_and_y_may_be_the_other_way_round(self):
        self.finder.outputs = ("b_A", "a_A")
        self.run_autoposition(1.0, 2.0)
        self.assertEqual(self.linear.center, (2.0, 1.0))

    def test_the_names_offered_are_those_of_the_list(self):
        self.assertEqual(self.router.artificial_names(), (LINEAR, POLAR))


class ScanTests(CenterCase):
    def scan(self, *levels):
        logic = ScanLogic(channels=self.channels.service)
        errors = []
        logic.sig_scan_error.connect(errors.append)
        logic.initialize_scan_data({"levels": {f"level{i}": one for i, one in enumerate(levels)}})
        logic.reset_flags()
        logic.go_scan = True
        logic.run()
        self.assertEqual(errors, [])
        return logic.level_data_arrays[0]

    def three_lines(self, inner, outer):
        self.finder.finds = [(1.0, 0.0), (2.0, 0.0), (3.0, 1.0)]
        record, _shared = self.channels.artificial_in_scan([inner, outer], [inner, outer])
        data = self.scan(
            level([inner], [[-1.0, 0.0, 1.0]], ["a_A", "b_A"]),
            level(["autopos_position"], [[1.0]]),
            level([outer], [[-0.5, 0.0, 0.5]]),
        ).reshape(2, 3, 3)
        used = [(center["x"], center["y"]) for center in record[0]["centers_used"]]
        # The first write of ``outer`` comes before the first run.
        self.assertEqual(used, [(0.0, 0.0), (1.0, 0.0), (2.0, 0.0), (3.0, 1.0)])
        return data.tolist()

    def test_polar_lines_around_the_point_of_each_run(self):
        """across outside, a run before each line, along inside. The run
        moves the outputs; across stays what the scan set."""
        self.polar.apply_config({**self.polar.to_config(), "angle": 90.0})
        self.finder.target = POLAR
        x, y = self.three_lines(ALONG, ACROSS)
        self.assertEqual(x, [[1.5] * 3, [2.0] * 3, [2.5] * 3])
        self.assertEqual(y, [[-1.0, 0.0, 1.0], [-1.0, 0.0, 1.0], [0.0, 1.0, 2.0]])

    def test_linear_lines_around_the_point_of_each_run(self):
        self.finder.target = LINEAR
        x, y = self.three_lines(N, E)
        self.assertEqual(x, [[0.25, 0.75, 1.25], [1.5, 2.0, 2.5], [2.75, 3.25, 3.75]])
        self.assertEqual(y, [[-0.25, 0.25, 0.75], [-0.5, 0.0, 0.5], [0.25, 0.75, 1.25]])

    def test_a_run_in_the_same_scan_point_comes_first(self):
        for target, channels in ((LINEAR, (N, E)), (POLAR, (ALONG, ACROSS))):
            with self.subTest(target):
                self.finder.target, self.finder.finds = target, [(1.0, 0.0), (2.0, 0.0)]
                x, y = self.scan(
                    level([*channels, "autopos_position"], [[0.0, 2.0], [0.0, 0.0], [1.0, 1.0]], ["a_A", "b_A"])
                ).reshape(2, 2)
                wanted = ((1.0, 3.0), (0.0, 1.0)) if target == LINEAR else ((1.0, 4.0), (0.0, 0.0))
                self.assertEqual((tuple(x), tuple(y)), wanted)

    def test_refused_points_are_only_counted_when_the_center_stays(self):
        sweep = ((N,), [[0.0, 30.0]])
        count = lambda *levels: [found.skipped for found in count_skipped_points(self.channels.service, levels)]
        self.finder.target = LINEAR
        self.assertEqual(count(sweep), [1])
        self.assertEqual(count(sweep, (("autopos_position",), [[1.0, 1.0]])), [])
        self.finder.target = ""
        self.assertEqual(count(sweep, (("autopos_position",), [[1.0, 1.0]])), [2])


class RealAutoPositionTests(CenterCase):
    """The real run of ``devices/auto_position`` over the real router."""

    def setUp(self):
        super().setUp()
        self.spot = [0.0, 0.0]
        outputs = self.outputs

        class Detector(FakeDevice):
            def discover(inner):
                return {}, {"X": lambda: 1.0 / (1.0 + 400.0 * math.dist(outputs(), self.spot) ** 2)}

        self.host.devices["det"] = Detector()
        logic = AutoPositionLogic()
        self.addCleanup(logic.terminate_dev)
        logic.discover = lambda: ({"position": logic.set_position}, {"x": logic.get_x})
        self.host.devices["ap"] = SimpleNamespace(logic=logic, discover=logic.discover)
        self.channels.refresh()
        logic.configure_command_router(self.router, "ap")
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        bounds = dict(x_min=-0.5, x_max=0.5, y_min=-0.5, y_max=0.5, x_points=21, y_points=21)
        geometry = replace(
            MapSettings(),
            x=Channel("a", "A"),
            y=Channel("b", "A"),
            signal=Channel("det", "X"),
            settle_s=0.0,
            sample_interval_s=0.0,
            **bounds,
        )
        logic.apply_settings(PositionSettings(geometry, directory=folder.name))
        self.logic = logic

    def test_lines_through_a_spot_that_drifts(self):
        self.logic.acquire_reference()
        self.logic.set_center_target(True, POLAR)
        self.spot[:] = (0.1, -0.05)
        self.assertTrue(self.write("ap_position", 1.0).written)
        self.assertAlmostEqual(self.polar.center[0], 0.1, delta=0.01)
        self.assertAlmostEqual(self.polar.center[1], -0.05, delta=0.01)
        self.write(ALONG, 0.2)
        self.assert_outputs(self.polar.center[0] + 0.2, self.polar.center[1])

    def test_a_renamed_channel_stops_the_run_before_it_moves(self):
        self.logic.acquire_reference()
        self.logic.set_center_target(True, POLAR)
        self.set.rename(self.set.entries[1].entry_id, "Top")
        before = self.outputs()
        with self.assertRaisesRegex(Exception, "no artificial channel named 'Polar'"):
            self.write("ap_position", 1.0)
        self.assertEqual(self.outputs(), before)


class MapTests(CenterCase):
    """The lines in the plot are where the channel puts them."""

    def assert_whole(self, value):
        self.assertAlmostEqual(value, round(value), places=6)

    def test_linear_lines(self):
        self.linear.place_center((1.0, -2.0))
        region = (-10.0, 6.0, -10.0, 10.0)
        lines = linear_lines(self.linear, region)
        self.assertGreater(len(lines.grid), 6)
        for line in lines.grid:
            start, end = (self.linear.values_at(point) for point in line)
            same = "n" if abs(start["n"] - end["n"]) < 1e-9 else "E"
            self.assertAlmostEqual(start[same], end[same])
            self.assert_whole(start[same])
        self.assertEqual([name for name, _line in lines.axes], ["n", "E"])
        n_axis = lines.axes[0][1]
        self.assertLess(self.linear.values_at(n_axis[0])["n"], self.linear.values_at(n_axis[1])["n"])
        for x, y, text, index in lines.numbers:
            values = self.linear.values_at((x, y))
            self.assertAlmostEqual(values["nE"[index]], float(text))
            self.assertAlmostEqual(values["En"[index]], 0.0)
        for points in (*lines.grid, *(line for _name, line in lines.axes)):
            self.assertTrue(np.all((points >= (-10.0 - 1e-9, -10.0 - 1e-9)) & (points <= (6.0 + 1e-9, 10.0 + 1e-9))))

    def test_polar_lines(self):
        self.polar.apply_config({**self.polar.to_config(), "angle": 30.0, "center": {"x": 1.0, "y": 0.0}})
        lines = polar_lines(self.polar, (-3.0, 3.0, -3.0, 3.0))
        circles = [points for points in lines.grid if len(points) > 2]
        self.assertGreater(len(circles), 3)
        for points in circles:
            inside = points[~np.isnan(points[:, 0])]
            self.assertTrue(np.all(np.abs(inside) <= 3.0))
            radii = np.hypot(inside[:, 0] - 1.0, inside[:, 1])
            self.assertAlmostEqual(np.ptp(radii), 0.0) if len(radii) else None
        along = lines.axes[0][1]
        self.assertAlmostEqual(math.degrees(math.atan2(*(along[1] - along[0])[::-1])), 30.0)
        for x, y, text, index in lines.numbers:
            values = list(self.polar.values_at((x, y)).values())
            self.assertAlmostEqual(values[index], float(text))
            self.assertAlmostEqual(values[1 - index], 0.0)

    def test_a_center_outside_the_region_or_no_region(self):
        self.linear.place_center((50.0, 0.0))
        lines = linear_lines(self.linear, (-1.0, 1.0, -1.0, 1.0))
        self.assertEqual(lines.numbers, [])
        self.assertTrue(lines.grid)
        self.polar.place_center((50.0, 0.0))
        self.assertLess(len(polar_lines(self.polar, (-1.0, 1.0, -1.0, 1.0)).grid), 20)
        window = ArtificialChannelsWindow(self.channels)
        self.addCleanup(window.deleteLater)
        page = window.current_page
        page.low_boxes[0].setValue(2.0)
        page.high_boxes[0].setValue(2.0)  # an output that may not move
        self.assertIn("press Set Config", page.message_label.text())
        page.low_boxes[0].setValue(3.0)
        self.assertIn("low 3.0 > high 2.0", page.message_label.text())


class WindowTests(CenterCase):
    def setUp(self):
        super().setUp()
        self.window = ArtificialChannelsWindow(self.channels)
        self.addCleanup(self.window.deleteLater)
        self.page = self.window.current_page

    def test_center_boxes_and_points_follow_each_other(self):
        page = self.page
        page.center_boxes[0].setValue(0.5)
        self.assertEqual([pair[0][0].value() for pair in page.pair_boxes], [0.5, 1.5, 0.5])
        page.pair_boxes[0][0][1].setValue(1.0)
        page.pair_boxes[1][0][1].setValue(1.0)
        page.pair_boxes[2][0][1].setValue(2.0)
        self.assertEqual([box.value() for box in page.center_boxes], [0.5, 1.0])
        self.assertEqual(self.linear.center, (0.0, 0.0))
        self.assertAlmostEqual(page.plot.points["center"].getData()[0][0], 0.5)
        page.setconfig_pushButton.click()
        self.assertEqual(self.linear.center, (0.5, 1.0))
        self.assertEqual(self.outputs(), (0.0, 0.0))

    def test_a_run_shows_the_new_center(self):
        self.router.set_center(LINEAR, {"a_A": 1.0, "b_A": 2.0}, "autopos")
        self.app.processEvents()
        page = self.page
        self.assertEqual([box.value() for box in page.center_boxes], [1.0, 2.0])
        self.assertEqual(page.pair_boxes[1][0][0].value(), 2.0)
        self.assertEqual(page.message_label.text(), "")
        self.assertIn("autopos set the center to a_A=1, b_A=2", page.log_plainTextEdit.toPlainText())

    def test_a_run_keeps_the_other_edits(self):
        page = self.page
        page.high_boxes[0].setValue(4.0)
        self.router.set_center(LINEAR, {"a_A": 1.0, "b_A": 2.0}, "autopos")
        self.app.processEvents()
        self.assertEqual((page.high_boxes[0].value(), page.center_boxes[0].value()), (4.0, 1.0))
        self.assertIn("press Set Config", page.message_label.text())
        page.setconfig_pushButton.click()
        self.assertEqual(self.linear.center, (1.0, 2.0))
        self.assertEqual(self.linear.original_channel_limits["a_A"], (-10.0, 4.0))

    def test_points_on_a_line_are_reported_and_not_drawn(self):
        self.page.pair_boxes[2][0][1].setValue(0.0)
        self.assertIn("non-collinear", self.page.message_label.text())
        self.assertIs(self.page._shown, self.page.logic)

    def test_the_cursor_shows_four_values(self):
        page = self.page
        page.plot.sig_cursor.emit((1.0, 0.5))
        self.assertEqual([shown.text() for shown in page.cursor_names], ["a_A", "b_A", "n", "E"])
        self.assertEqual([shown.text() for shown in page.cursor_labels], ["1", "0.5", "1.5", "0.5"])
        self.assertEqual(page.cursor_note.text(), "")
        page.plot.sig_cursor.emit((11.0, 0.0))
        self.assertEqual(page.cursor_note.text(), "outside")
        page.plot.sig_cursor.emit(None)
        self.assertEqual([shown.text() for shown in page.cursor_labels], [""] * 4)

    def test_a_click_fills_the_new_values_and_moves_nothing(self):
        page = self.page
        page.plot.sig_clicked.emit(1.0, 0.5)
        self.assertEqual([box.value() for box in page.new_boxes], [1.5, 0.5])
        page.plot.sig_clicked.emit(11.0, 0.0)  # outside the limits
        self.assertEqual([box.value() for box in page.new_boxes], [1.5, 0.5])
        self.assertEqual(self.outputs(), (0.0, 0.0))
        page.setvalue_pushButton.click()
        page._move_thread.join()
        self.app.processEvents()
        self.assert_outputs(1.0, 0.5)
        for kind in ("now", "target"):
            self.assertEqual([list(axis) for axis in page.plot.points[kind].getData()], [[1.0], [0.5]])


if __name__ == "__main__":
    unittest.main()
