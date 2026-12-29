"""The safety gate seen from the main window: router answers, the question
before a scan or queue with points outside a limit, and the report at its end
(phase 2 PR 16). A real ``MainWindow`` with simulated devices."""

import copy
import json
import os
import unittest
from unittest import mock

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import numpy as np
from PyQt6 import QtWidgets

from core.measurement_io import Channel, RouterIO
from core.scan_logic import ScanLogic
from core.scan_messages import ask_run_anyway, refused_write_lines
from core.scanlist import ScanItem
from zcore.channels import WriteSource
from zcore.device_config import DeviceEntry, ScanRange
from zcore.safety import AuditLog
from zcore.scan_settings import ControlChannel, DeviceChannels, wider_than_device

from tests.test_sim_device_parity import MOCK, SIM, TwoDeviceWindowCase


class SafetyGateWindowTests(TwoDeviceWindowCase):
    def setUp(self):
        super().setUp()
        self.window.channels.set_scan_range_limits({
            (MOCK, "channel_A"): (-1.0, 1.0),
            (SIM, "channel_A"): (-1.0, 1.0),
        })

    # --- router ----------------------------------------------------------

    def _route(self, channel, value, device=SIM):
        return self.window.command_router.route_command(
            {
                "request_id": "1",
                "source_device": "test",
                "action": "write",
                "target_device": device,
                "channel": channel,
                "value": value,
            }
        )

    def test_refused_router_write_is_an_error_response_with_the_reason(self):
        for device in (MOCK, SIM):
            with self.subTest(device=device):
                response = self._route("channel_A", 5.0, device)
                self.assertFalse(response["ok"])
                self.assertEqual(response["error_code"], "write_refused")
                self.assertIn("outside scan limit: 5.0 not in [-1.0, 1.0]", response["error_message"])
        self.assertTrue(self._route("channel_A", 0.5)["ok"])
        self.assertFalse(self._route("channel_A", float("nan"))["ok"])
        self.assertIn("outside device limit", self._route("channel_B", 50.0)["error_message"])

    def test_coordinator_check_agrees_with_the_gate(self):
        io = RouterIO(self.window.command_router, "test")
        io.refresh()
        channel_a, channel_b = Channel(SIM, "channel_A"), Channel(SIM, "channel_B")
        for ref, value, allowed in (
            (channel_a, 0.5, True),
            (channel_a, 5.0, False),
            (channel_b, 5.0, True),
            (channel_b, 50.0, False),
        ):
            with self.subTest(ref=ref, value=value):
                self.assertEqual(self._route(ref.channel, value)["ok"], allowed)
                if allowed:
                    io.validate(ref, "writable", value)
                else:
                    with self.assertRaisesRegex(ValueError, "refused: outside"):
                        io.validate(ref, "writable", value)

    # --- a scan ------------------------------------------------------------

    def _levels(self, scan, values):
        """Point the scan window's level 0 at ``sim`` with ``values``."""
        level = scan.info["levels"]["level0"]
        level["setters"] = {"setter0": {"channel": f"{SIM}_channel_A"}}
        level["setting_array"] = np.array([values], dtype=float)
        scan.info["levels"] = {"level0": level}
        # The arrays above stand for what the level editor would build.
        scan.update_alllevel_setting_array = lambda: None

    def _scan_item(self, values):
        item = ScanItem(
            "scan",
            copy.deepcopy(self.window.info),
            self.window.setter_equipment_info,
            self.window,
            self.window.getter_equipment_info,
        )
        self.addCleanup(item.deleteLater)
        self._levels(item.scan, values)
        return item

    def test_scan_button_asks_only_when_points_lie_outside(self):
        scan = self._scan_item([0.0, 5.0, 1.0]).scan
        scan._start_scan_now = mock.Mock(return_value=True)
        with mock.patch("core.scan.ask_run_anyway", return_value=False) as ask:
            scan._when_scan_button_clicked()
        self.assertEqual(
            ask.call_args.args[2],
            [f"{SIM}_channel_A: 1 of 3 points, outside scan limit [-1, 1]"],
        )
        scan._start_scan_now.assert_not_called()
        self.assertIn("Not started", scan.message_line.message())

        with mock.patch("core.scan.ask_run_anyway", return_value=True):
            scan._when_scan_button_clicked()
        scan._start_scan_now.assert_called_once_with()

        self._levels(scan, [0.0, 1.0])
        with mock.patch("core.scan.ask_run_anyway") as ask:
            scan._when_scan_button_clicked()
        ask.assert_not_called()

    def test_a_failed_count_never_stops_a_start(self):
        scan = self._scan_item([5.0]).scan
        with mock.patch("core.scan.count_skipped_points", side_effect=RuntimeError("bad")):
            self.assertEqual(scan.skipped_point_lines(), [])
        self.assertIn("were not counted", scan.logStatus_textEdit.toPlainText())

    def test_queue_asks_once_for_all_its_scans_before_it_starts(self):
        scanlist = self.window.scanlist
        for values in ([5.0, 0.0], [0.0], [6.0]):
            scanlist.queue_model.add_pending(self._scan_item(values))
        with (
            mock.patch.object(scanlist, "_queue_start_problems", return_value=[]),
            mock.patch("core.scanlist.ask_run_anyway", return_value=False) as ask,
        ):
            scanlist.start_queue()
        ask.assert_called_once()
        lines = ask.call_args.args[2]
        self.assertEqual([line[:2] for line in lines], ["#1", "#3"])
        self.assertFalse(scanlist.queue_model.is_run_active)

    def test_the_end_of_a_scan_names_what_was_refused(self):
        logic = ScanLogic(channels=self.window.channel_service)
        level = {
            "setters": {"setter0": {"channel": f"{SIM}_channel_A"}},
            "getters": [f"{SIM}_channel_B"],
            "setting_array": np.array([[0.0, 5.0, 6.0]]),
            "settle_time": 0.0,
            "start_wait_time": 0.0,
            "manual_set_before": [{f"{SIM}_channel_B": 50.0}],
            "manual_set_after": [],
        }
        logic.initialize_scan_data({"levels": {"level0": level}})
        logic.scan()
        np.testing.assert_array_equal(
            np.isnan(logic.level_data_arrays[0][0]), [False, True, True]
        )
        self.assertEqual(
            refused_write_lines(logic),
            [
                f"[Skipped points] {SIM}_channel_A: 2 point(s) not set, recorded as NaN; "
                "first 5.0: outside scan limit: 5.0 not in [-1.0, 1.0] V",
                f"[Manual set] {SIM}_channel_B = 50.0 was not set: "
                "outside device limit: 50.0 not in [-10.0, 10.0] V",
            ],
        )

    def test_the_end_report_reaches_the_saved_scan_log(self):
        scan = self._scan_item([0.0]).scan
        scan.logic.refused_points = {}
        scan.logic.refused_manual_sets = {("a_x", 1.0): "outside scan limit"}
        scan._finalize_scan_outputs = lambda: None
        scan.scan_finished()
        self.assertTrue(any("[Manual set] a_x = 1.0 was not set" in line for line in scan.info["scan_log"]))
        json.dumps(scan.info["scan_log"])

    def test_panel_writes_reach_the_audit_log(self):
        audit = self.window.channel_service.audit = AuditLog(self.directory / "log")
        panel = self.window.equips[SIM]
        panel._write("channel_A", 5.0)  # outside the scan range: a panel may
        panel._write("channel_A", 50.0)
        self.window.channel_service.write(f"{SIM}_channel_A", 0.0, WriteSource.QUEUE)
        lines = [line.split("\t")[1:5] for line in audit.path.read_text(encoding="utf-8").splitlines()]
        self.assertCountEqual(
            lines,
            [
                ["panel", f"{SIM}_channel_A", "5.0", "written"],
                ["panel", f"{SIM}_channel_A", "50.0", "refused"],
                ["queue", f"{SIM}_channel_A", "0.0", "written"],
            ],
        )


class QuestionTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])

    def _answer(self, text, lines):
        def click(box):
            self.shown = box.informativeText()
            self.default = box.defaultButton().text()
            next(b for b in box.buttons() if text in b.text().replace("&", "")).click()

        with mock.patch.object(QtWidgets.QMessageBox, "exec", click):
            return ask_run_anyway(None, "title", lines)

    def test_run_anyway_or_cancel(self):
        self.assertTrue(self._answer("Run anyway", ["a"]))
        self.assertFalse(self._answer("Cancel", ["a"]))
        self.assertIn("Cancel", self.default.replace("&", ""))

    def test_a_long_list_is_cut(self):
        self._answer("Cancel", [f"line {n}" for n in range(30)])
        self.assertIn("line 19", self.shown)
        self.assertIn("and 10 more", self.shown)


class WiderRangeTests(unittest.TestCase):
    def test_a_scan_range_beyond_the_device_is_reported(self):
        channels = DeviceChannels(
            controls=(
                ControlChannel("a", max_range=(-1.0, 1.0)),
                ControlChannel("b", max_range=(-1.0, 1.0)),
                ControlChannel("c"),
            )
        )
        entry = DeviceEntry(
            name="dev",
            driver="sim_device",
            scan_ranges={"a": ScanRange(None, 2.0), "b": ScanRange(-1.0, 0.5), "c": ScanRange(-9.0, 9.0)},
        )
        self.assertEqual(
            wider_than_device(entry, channels),
            [
                "The scan range of dev_a reaches beyond the device's range -1 to 1; "
                "the narrower limit applies."
            ],
        )


if __name__ == "__main__":
    unittest.main()
