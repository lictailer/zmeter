"""The polar artificial channel (phase 2 U5): lines through a center. The
center from autoposition: ``tests/test_artificial_center.py``. No hardware."""

import json
import math
import os
import tempfile
import unittest
from unittest import mock

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PyQt6 import QtWidgets

from core.artificial_channels_window import ArtificialChannelsWindow
from core.scan_logic import ScanLogic
from tests.fake_channel_host import FakeChannelHost, FakeDevice
from tests.test_artificial_channel_set import level
from zcore.channels.results import WriteSource
from zcore.channels.session_channels import SessionChannels
from zcore.channels.skip_count import count_skipped_points

ALONG, ACROSS, ANGLE = (f"artificial_channel_{name}" for name in ("along", "across", "angle"))
CENTER_X, CENTER_Y = "artificial_channel_center_x", "artificial_channel_center_y"


class PolarCase(unittest.TestCase):
    def setUp(self):
        self.devices = {name: FakeDevice() for name in ("a", "b", "c")}
        self.host = FakeChannelHost(self.devices)
        self.channels = SessionChannels(self.host)
        self.addCleanup(self.channels.close)
        self.set = self.channels.artificial
        self.entry = self.channels.change_artificial(lambda: self.set.create("polar"))
        self.polar = self.entry.channel
        self.polar.ramp_wait_ms = 0.0
        self.configure()

    def configure(self, limits=(-10.0, 10.0), outputs=("a_A", "b_A"), **rest):
        config = {
            "original_channels": dict(zip("xy", outputs)),
            "original_channel_limits": {"x": list(limits), "y": list(limits)},
            **rest,
        }
        self.channels.change_artificial(lambda: self.polar.apply_config(config))

    def write(self, channel, value):
        return self.channels.service.write(channel, value, WriteSource.QUEUE)

    def outputs(self):
        return tuple(self.devices[name].values.get("A", 0.0) for name in "ab")

    def assert_outputs(self, x, y):
        for found, wanted in zip(self.outputs(), (x, y)):
            self.assertAlmostEqual(found, wanted, places=9)


class PositionTests(PolarCase):
    def place(self, along, across, angle):
        self.polar.move({"along": along, "across": across, "angle": angle})

    def test_0_degrees_points_to_x(self):
        self.configure(center={"x": 1.0, "y": 2.0})
        self.place(3.0, 0.5, 0.0)
        self.assertEqual(self.outputs(), (4.0, 2.5))

    def test_90_degrees_points_to_y(self):
        self.configure(center={"x": 1.0, "y": 2.0})
        self.place(3.0, 0.5, 90.0)
        self.assertEqual(self.outputs(), (0.5, 5.0))

    def test_the_angle_grows_counter_clockwise(self):
        self.place(2.0, 0.0, 30.0)
        self.assert_outputs(math.sqrt(3.0), 1.0)
        self.place(2.0, 1.0, 30.0)
        self.assert_outputs(math.sqrt(3.0) - 0.5, 1.0 + math.sqrt(3.0) / 2)

    def test_lengths_are_in_the_units_of_the_outputs(self):
        self.configure(center={"x": 1.0, "y": 0.0})
        self.place(2.0, 0.8, 40.0)
        read = self.channels.service.read
        self.assertAlmostEqual(read(ALONG), 2.0)
        self.assertAlmostEqual(read(ACROSS), 0.8)
        self.assertEqual(read(ANGLE), 40.0)
        self.assertAlmostEqual(math.dist(self.outputs(), (1.0, 0.0)), math.hypot(2.0, 0.8))

    def test_a_single_write_keeps_the_others(self):
        self.devices["a"].values["A"], self.devices["b"].values["A"] = 1.0, 0.5
        self.write(ALONG, 2.0)  # across = 0.5 is read from the outputs
        self.assert_outputs(2.0, 0.5)
        self.write(ANGLE, 90.0)
        self.assert_outputs(-0.5, 2.0)

    def test_the_move_is_a_straight_line_in_small_steps(self):
        seen = []
        with mock.patch.object(self.polar, "_write_original_channel_pair", side_effect=lambda x, y, ctx: seen.append((x, y)) or [True, True]):
            self.polar.move({"along": 5.0, "across": 0.0, "angle": 90.0})
        self.assertEqual((len(seen), seen[0], seen[-1]), (25, (0.0, 0.2), (0.0, 5.0)))
        seen.clear()
        self.devices["b"].values["A"] = 5.0
        self.configure(angle=90.0)
        self.write(ACROSS, 0.0)
        with mock.patch.object(self.polar, "_write_original_channel_pair", side_effect=lambda x, y, ctx: seen.append((x, y)) or [True, True]):
            self.write(ANGLE, 0.0)
        self.assertEqual((len(seen), seen[-1]), (25, (5.0, 0.0)))
        for x, y in seen:
            self.assertAlmostEqual(x + y, 5.0)

    def test_a_center_written_moves_at_the_next_write(self):
        self.write(ALONG, 1.0)
        before = self.outputs()
        self.assertTrue(self.write(CENTER_X, 3.0).written)
        self.assertEqual(self.outputs(), before)
        self.assertEqual(self.channels.service.read(CENTER_X), 3.0)
        self.write(ALONG, 1.0)
        self.assert_outputs(4.0, 0.0)

    def test_a_center_in_the_same_scan_point_is_written_first(self):
        write_many = self.channels.service.write_many
        for center in (1.0, 2.0):
            results = write_many({"artificial_channel": {ALONG: 0.5, CENTER_X: center}}, scan_point=True)
            self.assertEqual([result.channel for result in results], [CENTER_X, ALONG])
            self.assert_outputs(center + 0.5, 0.0)

    def test_a_target_outside_the_limits_moves_nothing(self):
        self.configure(limits=(-1.0, 1.0))
        result = self.write(ALONG, 5.0)
        self.assertTrue(result.refused)
        self.assertEqual(self.outputs(), (0.0, 0.0))


class ConfigTests(PolarCase):
    def test_round_trip(self):
        self.configure(angle=12.5, center={"x": 0.1, "y": -0.2}, channels={"along": "L"})
        saved = json.loads(json.dumps(self.polar.to_config()))
        self.assertEqual(saved["type"], "polar")
        self.assertEqual(self.polar.artificial_channels, ("L", "across", "angle", "center_x", "center_y"))
        self.configure()
        self.channels.change_artificial(lambda: self.polar.apply_config(saved))
        self.assertEqual(self.polar.to_config(), saved)

    def test_refused_settings(self):
        for settings, text in (
            ({"outputs": ("a_A", "a_A")}, "must be different"),
            ({"channels": {"along": "across"}}, "must be different"),
            ({"center": {"x": math.nan}}, "finite"),
        ):
            with self.subTest(settings), self.assertRaisesRegex(ValueError, text):
                self.configure(**settings)


class ScanTests(PolarCase):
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

    def test_a_point_outside_the_limits_is_nan(self):
        self.configure(limits=(-1.0, 1.0))
        levels = (level([ALONG], [[0.0, 1.0, 2.0]], ["a_A"]), level([ACROSS], [[0.0, 0.5]]))
        found = count_skipped_points(
            self.channels.service,
            [((ALONG,), levels[0]["setting_array"]), ((ACROSS,), levels[1]["setting_array"])],
        )
        self.assertEqual([(count.skipped, count.total) for count in found], [(2, 6)])
        data = self.scan(*levels).reshape(2, 3)
        for line in data:
            self.assertEqual(line[:2].tolist(), [0.0, 1.0])
            self.assertTrue(math.isnan(line[2]))

    def test_a_swept_center_is_not_counted(self):
        self.configure(limits=(-1.0, 1.0))
        found = count_skipped_points(
            self.channels.service, [((ALONG,), [[0.0, 5.0]]), ((CENTER_X,), [[0.0, 0.5]])]
        )
        self.assertEqual(found, [])

    def test_the_record_has_the_settings(self):
        self.configure(center={"x": 0.5, "y": 0.0})
        record, _shared = self.channels.artificial_in_scan([ALONG], [ALONG])
        self.scan(level([ALONG], [[0.0, 1.0]], ["a_A"]))
        entry = json.loads(json.dumps(record[0]))
        self.assertEqual((entry["name"], entry["type"]), ("Polar", "polar"))
        self.assertEqual(entry["center"], {"x": 0.5, "y": 0.0})
        self.assertEqual([center["x"] for center in entry["centers_used"]], [0.5])


class WindowTests(PolarCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])

    def setUp(self):
        super().setUp()
        self.window = ArtificialChannelsWindow(self.channels)
        self.addCleanup(self.window.deleteLater)
        self.window.select(self.entry.entry_id)
        self.page = self.window.current_page

    def test_new_offers_both_types(self):
        actions = self.window.new_button.menu().actions()
        self.assertEqual([action.text() for action in actions], ["Linear", "Polar"])
        actions[1].trigger()
        self.assertEqual(self.window.entry_list.currentItem().text(), "Polar 2")
        self.assertEqual(self.window.current_page.logic.artificial_channels[0], "along2")

    def test_set_config(self):
        page = self.page
        page.center_boxes[1].setValue(0.25)
        page.angle_box.setValue(30.0)
        page.name_edits["along"].setText("L")
        self.assertIn("press Set Config", page.message_label.text())
        self.assertEqual(self.polar.angle, 0.0)
        page.setconfig_pushButton.click()
        config = self.polar.to_config()
        self.assertEqual(config["center"], {"x": 0.0, "y": 0.25})
        self.assertEqual((config["angle"], config["channels"]["along"]), (30.0, "L"))
        self.assertEqual(page.name_labels[0].text(), "L")
        self.assertEqual(page.new_boxes[2].value(), 30.0)
        self.assertEqual(page.message_label.text(), "")

    def test_a_refusal_is_shown_and_changes_nothing(self):
        before = self.polar.to_config()
        self.page.name_edits["along"].setText("across")
        self.page.angle_box.setValue(5.0)
        self.assertIn("must be different", self.page.message_label.text())
        with mock.patch.object(QtWidgets.QMessageBox, "warning") as warning:
            self.page.setconfig_pushButton.click()
        self.assertIn("must be different", warning.call_args.args[2])
        self.assertEqual(self.polar.to_config(), before)
        self.assertEqual(self.page.name_edits["along"].text(), "along")

    def test_without_the_ramp_a_move_is_one_write(self):
        self.polar.apply_config({**self.polar.to_config(), "ramp": {"x": False, "y": False}})
        with mock.patch.object(self.polar, "_write_original_channel_pair") as written:
            self.write(ALONG, 3.0)
        self.assertEqual([call.args[:2] for call in written.call_args_list], [(3.0, 0.0)])

    def test_a_click_uses_the_new_angle(self):
        self.page.new_boxes[2].setValue(90.0)
        self.page.plot.sig_clicked.emit(1.0, 3.0)
        values = [box.value() for box in self.page.new_boxes]
        for found, wanted in zip(values, (3.0, -1.0, 90.0)):
            self.assertAlmostEqual(found, wanted)

    def test_a_scan_that_turns_the_line_turns_it_in_the_window(self):
        self.write(ALONG, 1.0)
        self.write(ANGLE, 90.0)
        self.app.processEvents()
        self.assertEqual(self.page.angle_box.value(), 90.0)
        self.assertEqual(self.page.message_label.text(), "")
        self.assertEqual(self.page.new_boxes[2].value(), 90.0)

    def test_set_and_read(self):
        self.page.new_boxes[0].setValue(2.0)
        self.page.setvalue_pushButton.click()
        self.page._move_thread.join()
        self.app.processEvents()
        self.assertEqual(self.outputs(), (2.0, 0.0))
        self.page.readvalue_pushButton.click()
        self.assertEqual(self.page.now_labels[0].text(), "2.000000")

    def test_a_file_of_another_type_is_refused(self):
        with tempfile.TemporaryDirectory() as folder:
            path = os.path.join(folder, "polar.json")
            self.configure(angle=20.0)
            with open(path, "w", encoding="utf-8") as handle:
                json.dump(self.polar.to_config(), handle)
            self.configure()
            with mock.patch.object(QtWidgets.QFileDialog, "getOpenFileName", return_value=(path, "")):
                self.page.loadconfig_pushButton.click()
                self.assertEqual(self.polar.angle, 20.0)
                self.window.select(self.set.entries[0].entry_id)
                linear = self.window.current_page
                linear.loadconfig_pushButton.click()
            self.assertIn("polar artificial channel, not a linear one", linear.log_plainTextEdit.toPlainText())


if __name__ == "__main__":
    unittest.main()
