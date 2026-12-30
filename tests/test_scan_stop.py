"""How a scan ends when something stops a move (real ScanLogic over fake
gates, no hardware)."""

from __future__ import annotations

import os
import time
import unittest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import numpy as np
from PyQt6 import QtCore, QtWidgets

from core.scan_logic import ScanLogic
from tests.gate_devices import GateLab
from zcore.channels import WriteStatus

APP = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])


class ScanStopTests(unittest.TestCase):
    def run_scan(self, lab, channel, stop):
        """Sweep ``channel``, call ``stop(logic)`` during it; the terminal result."""
        logic = ScanLogic(channels=lab.service)
        logic.initialize_scan_data({"levels": {"level0": {
            "setters": {"setter0": {"channel": channel}},
            "setting_array": np.array([np.linspace(0, 1, 20000)]),
            "getters": ["g1_plain"], "manual_set_before": [], "manual_set_after": [],
            "settle_time": 0.0, "start_wait_time": 0.0,
        }}})
        ends = []
        logic.sig_scan_terminal.connect(ends.append, QtCore.Qt.ConnectionType.DirectConnection)
        logic.go_scan = True
        logic.start()
        until = time.monotonic() + 5
        while logic.completed_points < 5 and time.monotonic() < until:
            time.sleep(0.005)
        stop(logic)
        self.assertTrue(logic.wait(5000))
        self.assertLess(ends[0]["completed_points"], ends[0]["total_points"])
        return ends[0]

    def lab(self):
        lab = GateLab(self, channel="plain")
        lab.write("E", 0.0)
        lab.write("n", 0.0)
        return lab

    def test_a_device_that_refuses_after_stop_is_not_a_failed_scan(self):
        lab = self.lab()

        def stop(logic):  # the order of Scan._request_logic_stop
            logic.request_stop()
            lab.runners["g1"].halt("force stop")

        self.assertIsNone(self.run_scan(lab, "g1_plain", stop)["error"])

    def test_a_move_that_someone_else_stopped_is_a_failed_scan(self):
        lab = self.lab()
        end = self.run_scan(lab, "artificial_channel_n", lambda _logic: lab.channels.stop_moves())
        self.assertIn("artificial_channel_n was stopped", end["error"])

    def test_the_stop_of_one_scan_leaves_the_moves_on_other_devices(self):
        lab = self.lab()
        lab.channels.stop_moves(("other_device",))
        self.assertTrue(lab.write("n", 0.5, scan_point=True).written)
        lab.channels.stop_moves(("g2",))
        self.assertIs(lab.write("n", 1.0, scan_point=True).status, WriteStatus.ABORTED)
        lab.channels.allow_moves(("g2",))
        self.assertTrue(lab.write("n", 1.0, scan_point=True).written)


if __name__ == "__main__":
    unittest.main()
