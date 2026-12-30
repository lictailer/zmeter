import os
import sys
import threading
import time
import types
import unittest
from types import SimpleNamespace
from unittest import mock

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

if "win32com" not in sys.modules:
    win32com_module = types.ModuleType("win32com")
    win32com_client_module = types.ModuleType("win32com.client")
    win32com_module.client = win32com_client_module
    sys.modules["win32com"] = win32com_module
    sys.modules["win32com.client"] = win32com_client_module

from PyQt6 import QtWidgets

from core.artificial_linear_page import ArtificialLinearPage
from core.artificial_channel_logic import ArtificialChannelLogic
from zcore.channels.artificial import ArtificialChannelPair
from zcore.channels.providers import HISTORY
from core.mainWindow import MainWindow
from core.scan_logic import ScanLogic
from tests.fake_channel_service import FakeArtificialPair, FakeChannelService


IDENTITY_COORDINATES = (
    ((0.0, 0.0), (0.0, 0.0)),
    ((1.0, 0.0), (1.0, 0.0)),
    ((0.0, 1.0), (0.0, 1.0)),
)


def _outputs(write_channel):
    """``(write, read)`` over outputs that keep what was written."""
    values = {}

    def write(value, channel):
        answer = write_channel(value, channel)
        values[channel] = value
        return answer

    return write, lambda channel: values.get(channel, 0.0)


def make_logic(
    write_channel,
    *,
    limits_x=(-1.5, 2.0),
    limits_y=(-1.0, 1.0),
    should_abort=None,
    resolve_device_label=None,
):
    write_channel, read_channel = _outputs(write_channel)
    logic = ArtificialChannelLogic(ArtificialChannelPair(
        write_channel=write_channel,
        read_channel=read_channel,
        original_channel_x_name="device_x_output",
        original_channel_y_name="device_y_output",
        artificial_channel_x_name="x",
        artificial_channel_y_name="y",
        coordinate_pairs=IDENTITY_COORDINATES,
        original_channel_x_limits=limits_x,
        original_channel_y_limits=limits_y,
        should_abort_ramp=should_abort,
        resolve_device_label=resolve_device_label,
    ))
    logic.pair.ramp_wait_ms = 0.0
    return logic


def make_coupled_logic(
    write_channel,
    *,
    read_channel=None,
    should_abort=None,
):
    write_channel, read_outputs = _outputs(write_channel)
    logic = ArtificialChannelLogic(ArtificialChannelPair(
        write_channel=write_channel,
        read_channel=read_channel or read_outputs,
        original_channel_x_name="device_A",
        original_channel_y_name="device_B",
        artificial_channel_x_name="n",
        artificial_channel_y_name="E",
        original_channel_x_limits=(-1.0, 1.0),
        original_channel_y_limits=(-1.0, 1.0),
        should_abort_ramp=should_abort,
        resolve_device_label=lambda _channel: "shared_device",
    ))
    logic.pair.ramp_wait_ms = 0.0
    return logic


class ArtificialChannelRampTests(unittest.TestCase):
    def test_artificial_getters_calculate_back_from_the_original_channels(self):
        values = {"device_A": 0.25, "device_B": -0.25}
        reads = []

        def read(channel):
            reads.append(channel)
            return values[channel]

        logic = make_coupled_logic(
            lambda value, channel: values.__setitem__(channel, value), read_channel=read
        )

        self.assertEqual(logic.read_channel_value("n"), 0.0)
        self.assertEqual(logic.read_channel_value("E"), 0.5)
        # One reading of the original channels serves both.
        self.assertEqual(reads, ["device_A", "device_B"])
        self.assertEqual(logic.read_channel_value("E"), 0.5)
        self.assertEqual(len(reads), 4)

        logic.set_artificial_channel_values(0.4, -0.2)

        self.assertAlmostEqual(logic.read_channel_value("n"), 0.4)
        self.assertAlmostEqual(logic.read_channel_value("E"), -0.2)

    def test_noisy_boundary_read_cannot_corrupt_the_next_ramp(self):
        writes = []
        read_count = 0

        def noisy_boundary_read(channel):
            nonlocal read_count
            read_count += 1
            return {
                "device_A": -0.999565,
                "device_B": 1.000435,
            }[channel]

        logic = make_coupled_logic(
            lambda value, channel: writes.append((channel, value)),
            read_channel=noisy_boundary_read,
        )
        logic.set_artificial_channel_values(0.0, -2.0)
        writes.clear()
        read_count = 0

        result = logic.set_channel_value("E", -1.9, is_scan_write=True)

        # The start is the last target, not a reading: no read, no noise.
        self.assertEqual(read_count, 0)
        self.assertFalse(result["skipped"])
        self.assertEqual(writes[0], ("device_A", -1.0))
        self.assertAlmostEqual(logic.read_channel_value("n"), 0.00087)
        self.assertEqual(logic._commanded_artificial_values, {"n": 0.0, "E": -1.9})

    def test_target_is_emitted_before_each_applied_waypoint(self):
        logic = make_logic(
            lambda _value, _channel: None,
            resolve_device_label=lambda _channel: "shared_device",
        )
        events = []
        logic.sig_target_changed.connect(
            lambda target: events.append(("target", dict(target)))
        )
        logic.sig_state_changed.connect(
            lambda state: events.append(("state", dict(state)))
        )

        logic.set_artificial_channel_values(0.08, 0.04)

        self.assertEqual(events[0], ("target", {"x": 0.08, "y": 0.04}))
        applied_states = [payload for event, payload in events if event == "state"]
        self.assertGreater(len(applied_states), 1)
        for state in applied_states:
            self.assertEqual(state["x"], state["device_x_output"])
            self.assertEqual(state["y"], state["device_y_output"])
        self.assertEqual(applied_states[-1]["x"], 0.08)
        self.assertEqual(applied_states[-1]["y"], 0.04)

    def test_rejected_target_emits_no_applied_state(self):
        writes = []
        logic = make_logic(
            lambda value, channel: writes.append((channel, value)),
            limits_x=(-0.05, 0.05),
            limits_y=(-0.05, 0.05),
        )
        targets = []
        applied_states = []
        logic.sig_target_changed.connect(lambda target: targets.append(dict(target)))
        logic.sig_state_changed.connect(lambda state: applied_states.append(dict(state)))

        result = logic.set_artificial_channel_values(0.10, 0.0)

        self.assertTrue(result["skipped"])
        self.assertEqual(targets, [{"x": 0.10, "y": 0.0}])
        self.assertEqual(applied_states, [])
        self.assertEqual(writes, [])
        self.assertEqual(logic.read_channel_value("x"), 0.0)

    def test_single_axis_write_uses_current_position_as_ramp_start(self):
        writes = []
        logic = make_logic(lambda value, channel: writes.append((channel, value)))
        logic.set_artificial_channel_values(0.155, 0.0)
        writes.clear()

        result = logic.set_channel_value("x", 0.41)

        x_values = [value for channel, value in writes if channel == "device_x_output"]
        self.assertEqual(x_values, [0.155, 0.2, 0.24, 0.28, 0.32, 0.36, 0.41])
        self.assertFalse(result["skipped"])
        self.assertEqual(logic._commanded_artificial_values, {"x": 0.41, "y": 0.0})

    def test_dual_axis_waypoints_follow_the_longer_axis(self):
        logic = make_logic(lambda _value, _channel: None)

        waypoints = logic._build_artificial_ramp_waypoints(
            0.0, 0.0, 0.20, 0.09, 0.04, 0.02
        )

        self.assertEqual(
            waypoints,
            [
                (0.0, 0.0),
                (0.04, 0.02),
                (0.08, 0.04),
                (0.12, 0.05),
                (0.16, 0.07),
                (0.20, 0.09),
            ],
        )

    def test_same_device_writes_are_sequential(self):
        write_order = []
        logic = make_logic(
            lambda _value, channel: write_order.append(channel),
            resolve_device_label=lambda _channel: "shared_device",
        )

        logic.set_artificial_channel_values(0.0, 0.0)

        self.assertEqual(write_order, ["device_x_output", "device_y_output"])

    def test_different_device_writes_run_concurrently(self):
        barrier = threading.Barrier(2)
        thread_ids = set()
        lock = threading.Lock()

        def write_channel(_value, _channel):
            with lock:
                thread_ids.add(threading.get_ident())
            barrier.wait(timeout=1.0)

        logic = make_logic(
            write_channel,
            resolve_device_label=lambda channel: channel,
        )

        logic.set_artificial_channel_values(0.0, 0.0)

        self.assertEqual(len(thread_ids), 2)

    def test_out_of_limit_ramp_never_writes_an_unsafe_value(self):
        writes = []
        logic = make_logic(
            lambda value, channel: writes.append((channel, value)),
            limits_x=(-0.05, 0.05),
            limits_y=(-0.05, 0.05),
            resolve_device_label=lambda _channel: "shared_device",
        )

        result = logic.set_channel_value("x", 0.10, is_scan_write=True)

        self.assertTrue(result["skipped"])
        self.assertEqual(result["reason"], "original_limit_exceeded")
        self.assertEqual(writes, [])
        self.assertEqual(logic._commanded_artificial_values, {"x": 0.0, "y": 0.0})

    def test_scan_skip_retains_target_for_complementary_channel(self):
        writes = []
        logic = make_coupled_logic(
            lambda value, channel: writes.append((channel, value))
        )
        logic.set_artificial_channel_values(2.0, 0.0)
        writes.clear()

        skipped = logic.set_channel_value("E", 0.2, is_scan_write=True)

        self.assertTrue(skipped["skipped"])
        self.assertEqual(writes, [])
        self.assertEqual(logic._commanded_artificial_values, {"n": 2.0, "E": 0.0})
        self.assertEqual(
            logic._scan_target_artificial_values,
            {"n": 2.0, "E": 0.2},
        )

        completed = logic.set_channel_value("n", -1.8, is_scan_write=True)

        self.assertFalse(completed["skipped"])
        self.assertEqual(logic._commanded_artificial_values, {"n": -1.8, "E": 0.2})
        self.assertEqual(
            logic._scan_target_artificial_values,
            logic._commanded_artificial_values,
        )

    def test_manual_skip_discards_the_rejected_target(self):
        writes = []
        logic = make_coupled_logic(
            lambda value, channel: writes.append((channel, value))
        )
        logic.set_artificial_channel_values(2.0, 0.0)
        writes.clear()

        skipped = logic.set_channel_value("E", 0.2)

        self.assertEqual(writes, [])
        self.assertEqual(logic._commanded_artificial_values, {"n": 2.0, "E": 0.0})

        completed = logic.set_channel_value("n", -1.8)

        self.assertTrue(skipped["skipped"])
        self.assertFalse(completed["skipped"])
        self.assertEqual(logic._commanded_artificial_values, {"n": -1.8, "E": 0.0})
        self.assertEqual(
            logic._scan_target_artificial_values,
            logic._commanded_artificial_values,
        )

    def test_read_reset_and_configuration_clear_pending_target(self):
        readings = {"device_A": 0.25, "device_B": -0.25}
        logic = make_coupled_logic(
            lambda _value, _channel: None,
            read_channel=lambda channel: readings[channel],
        )
        logic.set_artificial_channel_values(2.0, 0.0)
        logic.set_channel_value("E", 0.2, is_scan_write=True)

        logic.read_all_channel_values()

        self.assertEqual(logic._commanded_artificial_values, {"n": 0.0, "E": 0.5})
        self.assertEqual(
            logic._scan_target_artificial_values,
            logic._commanded_artificial_values,
        )

        logic.set_channel_value("E", 2.0, is_scan_write=True)
        logic.apply_configuration(
            original_channel_x_name="device_A",
            original_channel_y_name="device_B",
            artificial_channel_x_name="n",
            artificial_channel_y_name="E",
            coordinate_pairs=logic.default_coordinate_pairs,
            original_channel_x_limits=(-1.0, 1.0),
            original_channel_y_limits=(-1.0, 1.0),
        )
        # Set Config writes and reads nothing; the next use reads.
        self.assertEqual(logic._commanded_artificial_values, {"n": None, "E": None})
        self.assertEqual(
            logic._scan_target_artificial_values,
            logic._commanded_artificial_values,
        )

        logic.set_channel_value("n", 2.0, is_scan_write=True)
        logic.forget_pending_target()
        self.assertEqual(
            logic._scan_target_artificial_values,
            logic._commanded_artificial_values,
        )

    def test_force_stop_preserves_the_last_completed_waypoint(self):
        writes = []
        applied_states = []
        abort_checks = 0

        def should_abort():
            nonlocal abort_checks
            abort_checks += 1
            return abort_checks == 3

        logic = make_logic(
            lambda value, channel: writes.append((channel, value)),
            limits_x=(-1.0, 1.0),
            should_abort=should_abort,
            resolve_device_label=lambda _channel: "shared_device",
        )
        logic.sig_state_changed.connect(
            lambda state: applied_states.append(dict(state))
        )
        logic.pair.set_artificial_channel_values(0.0, 0.0)
        writes.clear()
        abort_checks = 0

        result = logic.set_channel_value("x", 0.10, is_scan_write=True)

        self.assertTrue(result["aborted"])
        self.assertEqual(logic._commanded_artificial_values, {"x": 0.02, "y": 0.0})
        self.assertEqual(
            logic._scan_target_artificial_values,
            logic._commanded_artificial_values,
        )
        self.assertEqual(result["state"]["x"], 0.02)
        self.assertEqual(applied_states[-1], result["state"])
        self.assertEqual(
            [value for channel, value in writes if channel == "device_x_output"],
            [0.0, 0.02],
        )


class ArtificialChannelWidgetTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])

    def test_target_and_current_labels_update_independently(self):
        logic = make_logic(lambda _value, _channel: None)
        widget = ArtificialLinearPage(
            logic,
            {"device_x": ["output"], "device_y": ["output"]},
        )
        try:
            logic.sig_target_changed.emit({"x": 0.5, "y": -0.25})
            logic.sig_state_changed.emit(
                {
                    "x": 0.1,
                    "y": -0.05,
                    "device_x_output": 0.1,
                    "device_y_output": -0.05,
                }
            )

            self.assertEqual(widget.target_labels[0].text(), "0.500000")
            self.assertEqual(widget.target_labels[1].text(), "-0.250000")
            self.assertEqual(widget.now_labels[0].text(), "0.100000")
            self.assertEqual(widget.now_labels[1].text(), "-0.050000")
            self.assertEqual(widget.now_labels[2].text(), "0.100000")
            self.assertEqual(widget.now_labels[3].text(), "-0.050000")
        finally:
            widget.close()

    def test_readback_menus_offer_history_only_where_there_is_one(self):
        values = {"gate_V": 0.5, "daq_AO0": 0.25}
        writes = []
        pair = ArtificialChannelPair(
            write_channel=lambda value, channel: writes.append((channel, value)),
            read_channel=values.__getitem__,
            readback=lambda output, source, fresh=False: values[output],
            default_readback=lambda output: {"gate_V": HISTORY, "daq_AO0": "daq_AO0"}.get(output, ""),
        )
        widget = ArtificialLinearPage(
            ArtificialChannelLogic(pair),
            {"gate": ["V"], "daq": ["AO0", "AO1"]},
            getter_equipment_info={"gate": ["V", "I"], "daq": ["AO0"], "artificial_channel": ["n"]},
            history_channels={"gate_V"},
        )
        try:
            x, y = widget.ocx_readback_menu, widget.ocy_readback_menu

            def choose(menu, channel):
                action = next(a for a in menu._iter_leaf_actions(menu.menu) if a.data() == channel)
                menu.update_name(action)

            choose(widget.ocx_nested_menu, "gate_V")
            choose(widget.ocy_nested_menu, "daq_AO1")
            self.assertEqual(x.choice_names, {HISTORY, "gate_V", "gate_I", "daq_AO0"})
            self.assertEqual(x.name, HISTORY)
            self.assertEqual(y.choice_names, {"gate_V", "gate_I", "daq_AO0"})
            self.assertEqual((y.name, y.button.text()), ("", "choose"))
            choose(widget.ocy_nested_menu, "daq_AO0")
            self.assertEqual(y.name, "daq_AO0")

            self.assertTrue(widget._on_set_config_clicked())
            self.assertEqual(writes, [])
            self.assertEqual(widget.now_labels[0].text(), "0.750000")
            self.assertEqual(widget.now_labels[1].text(), "0.250000")
            self.assertEqual(
                widget.logic.to_config()["readbacks"], {"x": HISTORY, "y": "daq_AO0"}
            )
            values["daq_AO0"] = 0.5
            widget.readvalue_pushButton.click()
            self.assertEqual(widget.now_labels[0].text(), "1.000000")
            self.assertEqual(writes, [])

            widget.refresh_readback_choices({"daq": ["AI0"]}, set())
            self.assertEqual((y.name, y.unresolved_name), ("", "daq_AO0"))
        finally:
            widget.close()

    def _wait_for_move(self, widget):
        deadline = time.monotonic() + 10
        while widget._move_thread is not None and time.monotonic() < deadline:
            self.app.processEvents()
            time.sleep(0.005)
        self.assertIsNone(widget._move_thread)

    def test_set_does_not_block_the_window_and_becomes_stop(self):
        writes = []
        reached = threading.Event()

        def write(value, channel):
            writes.append((channel, value))
            if len(writes) > 6:
                reached.set()

        logic = make_logic(write)
        logic.pair.ramp_wait_ms = 0.02
        # The two outputs were set to 0 before, so the move has steps.
        logic.set_artificial_channel_values(0.0, 0.0)
        widget = ArtificialLinearPage(logic, {"device_x": ["output"], "device_y": ["output"]})
        try:
            text = widget.setvalue_pushButton.text()
            widget.new_boxes[0].setValue(1.5)
            widget.setvalue_pushButton.click()
            self.assertEqual(widget.setvalue_pushButton.text(), "Stop")
            self.assertTrue(reached.wait(5))
            widget.setvalue_pushButton.click()
            self._wait_for_move(widget)
            self.assertEqual(widget.setvalue_pushButton.text(), text)
            self.assertLess(max(value for _channel, value in writes), 1.5)
            widget.setvalue_pushButton.click()
            self._wait_for_move(widget)
            self.assertIn(("device_x_output", 1.5), writes)
        finally:
            widget.close()

    def test_a_failed_set_is_reported(self):
        def write(_value, _channel):
            raise OSError("VI_ERROR_TMO")

        widget = ArtificialLinearPage(
            make_logic(write), {"device_x": ["output"], "device_y": ["output"]}
        )
        try:
            with mock.patch.object(QtWidgets.QMessageBox, "warning") as warning:
                widget.setvalue_pushButton.click()
                self._wait_for_move(widget)
            self.assertIn("VI_ERROR_TMO", warning.call_args.args[2])
        finally:
            widget.close()

    def test_standard_log_reports_ready_state_and_limit_skip(self):
        logic = make_logic(lambda _value, _channel: None)
        widget = ArtificialLinearPage(
            logic,
            {"device_x": ["output"], "device_y": ["output"]},
        )
        try:
            logic.set_artificial_channel_values(3.0, 0.0)
            self.app.processEvents()
            log_text = widget.log_plainTextEdit.toPlainText()
            self.assertRegex(
                log_text,
                r"\[\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}\] \[INFO\]",
            )
            self.assertIn("Artificial channel ready", log_text)
            self.assertIn("[WARNING]", log_text)
            self.assertIn("mapped original channels out of limit", log_text)
        finally:
            widget.close()


class ScanAbortTests(unittest.TestCase):
    def test_aborted_ramp_stops_remaining_artificial_channel_writes(self):
        pair = FakeArtificialPair()
        pair.answer = {"aborted": True}
        scan_logic = ScanLogic(channels=FakeChannelService((), artificial=pair))
        scan_logic.received_stop = False
        scan_logic._build_write_payload = lambda *_indices: {
            "artificial_channel": {"n": 0.1, "E": 0.2}
        }

        # Nobody stopped this scan: it must not end as a complete one.
        with self.assertRaisesRegex(RuntimeError, "artificial_channel_n was stopped"):
            scan_logic.multi_thread_write(0, 0)
        self.assertEqual(pair.calls, [("n", 0.1, True)])

        scan_logic.received_stop = True  # its own Stop
        scan_logic.multi_thread_write(0, 0)


class ForceStopFlagTests(unittest.TestCase):
    def test_force_stop_stays_set_until_equipment_restart(self):
        main_window = SimpleNamespace(
            channels=mock.Mock(),
            device_manager=mock.Mock(shutdown_started=False),
            shutting_down=False,
            _report_lifecycle_failures=lambda _report: None,
            _raise_lifecycle_failures=lambda _report: None,
        )

        MainWindow.force_stop_equipments(main_window)
        MainWindow.stop_equipments_for_scanning(main_window)
        main_window.channels.stop_moves.assert_called_once_with(None)
        main_window.channels.allow_moves.assert_not_called()

        MainWindow.start_equipments(main_window)
        main_window.channels.allow_moves.assert_called_once_with(None)

    def test_equipment_restart_is_suppressed_during_shutdown(self):
        class Manager:
            shutdown_started = True

            def __init__(self):
                self.start_calls = 0

            def start_after_scan(self):
                self.start_calls += 1

        manager = Manager()
        main_window = SimpleNamespace(
            channels=mock.Mock(),
            shutting_down=True,
            device_manager=manager,
        )

        self.assertIsNone(MainWindow.start_equipments(main_window))
        main_window.channels.allow_moves.assert_not_called()
        self.assertEqual(manager.start_calls, 0)


if __name__ == "__main__":
    unittest.main()
