from __future__ import annotations

import os
import tempfile
import unittest
from contextlib import redirect_stderr
from io import StringIO
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PyQt6 import QtCore, QtWidgets

import start_zmeter
from core.mainWindow import MainWindow
from core.device_management import (
    DeviceLifecycleError,
    LifecycleFailure,
    LifecycleReport,
)
from core.scan import Scan, ScanChannelReference
from core.scan_info import ScanInfo
from core.scan_logic import ScanLogic
from core.scanlist import ScanListShutdownTimeoutError
from core.shared_runtime import RuntimeServices
from tests.fake_channel_service import FakeArtificialPair, FakeChannelService
from tests.device_config_fixture import (
    create_device_manager_start,
    create_main_window,
    write_test_json_config,
)


class DeviceManagerMainWindowTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])

    def setUp(self):
        self.temp_directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp_directory.cleanup)
        self.services = RuntimeServices()
        self.addCleanup(self.services.shutdown)
        self.config_path = write_test_json_config(
            Path(self.temp_directory.name) / "device_config.json"
        )
        self.start = create_device_manager_start(self.services, self.config_path)
        self.manager = self.start.manager
        self.window = create_main_window(
            self.start, self.temp_directory.name, info=ScanInfo
        )
        self.addCleanup(self._cleanup_window)

    def _cleanup_window(self):
        if not self.window._session_shutdown_complete:
            self.window.shutdown_session()
        self.window.hide()
        self.window.deleteLater()
        self.app.processEvents()

    def _wait_operation(self, operation, timeout_ms=5_000):
        timer = QtCore.QElapsedTimer()
        timer.start()
        while not operation.done and timer.elapsed() < timeout_ms:
            self.app.processEvents()
            QtCore.QThread.msleep(1)
        self.assertTrue(operation.done)
        for _ in range(3):
            self.app.processEvents()
        return operation.result

    def test_manager_snapshot_preserves_exact_static_catalog_and_button_order(self):
        self.assertEqual(
            tuple(self.window.equips),
            ("mock_device_1", "mock_device_2"),
        )
        self.assertEqual(
            [button.text() for button in self.window.open_equipment_buttons],
            ["mock_device_1", "mock_device_2"],
        )
        for label in ("mock_device_1", "mock_device_2"):
            self.assertEqual(self.window.equips[label].windowTitle(), label)
            self.assertFalse(self.window.equips[label].logic.hardware.connected)
            self.assertEqual(
                self.window.setter_equipment_info[label],
                ["channel_A", "channel_B", "ramp_channel_A", "ramp_channel_B"],
            )
            # spectrum and frame are array getters: scan-only, so the router
            # catalog below leaves them out of "readable".
            self.assertEqual(
                self.window.getter_equipment_info[label],
                ["channel_A", "channel_B", "frame", "random_channel", "spectrum"],
            )
            self.assertIs(
                self.window.equips[label].command_router,
                self.window.command_router,
            )
            self.assertEqual(self.window.equips[label].device_label, label)

        self.assertEqual(
            self.window.channels.router_catalog(),
            {
                "artificial_channel": {
                    "readable": ["n", "E"],
                    "writable": ["n", "E"],
                },
                "default": {
                    "readable": [],
                    "writable": ["wait", "count", "slack_notification"],
                },
                "mock_device_1": {
                    "readable": ["channel_A", "channel_B", "random_channel"],
                    "writable": [
                        "channel_A",
                        "channel_B",
                        "ramp_channel_A",
                        "ramp_channel_B",
                    ],
                },
                "mock_device_2": {
                    "readable": ["channel_A", "channel_B", "random_channel"],
                    "writable": [
                        "channel_A",
                        "channel_B",
                        "ramp_channel_A",
                        "ramp_channel_B",
                    ],
                },
            },
        )
        self.assertFalse(self.services.visa.diagnostics["manager_created"])
        self.assertFalse(self.services.kinesis.diagnostics["validated"])

    def test_slack_row_starts_inactive_and_channel_write_sends_nothing(self):
        panel = self.window.slack_panel
        self.assertFalse(panel.active_checkbox.isChecked())
        self.assertEqual(panel.email_edit.text(), "")
        self.assertFalse(self.window.slack_notifier.active)
        self.assertTrue(
            self.window.channels.service.write("default_slack_notification", 1.0)
        )
        self.assertTrue(self.window.slack_notifier._outbox.empty())

    def test_slack_is_registered_as_scan_finished_hook(self):
        hooks = self.window.scan_hooks
        self.assertTrue(hooks.has_scan_finished_hooks)
        # Slack is off, so nobody wants the plot screenshot.
        self.assertFalse(hooks.wants_plot_png(self.fail))

    def test_profile_filter_silently_skips_unknown_channels_end_to_end(self):
        filtered_path = write_test_json_config(
            Path(self.temp_directory.name) / "filtered.json",
            (
                {
                    "name": "filtered_mock",
                    "driver": "mock_device",
                    "address": "MOCK::INSTR",
                    "scan_channels": {
                        "control": ["missing_setter", "channel_A"],
                        "readout": ["channel_B", "missing_getter"],
                    },
                },
            ),
        )
        start = create_device_manager_start(self.services, filtered_path)
        manager = start.manager
        window = create_main_window(start, self.temp_directory.name, info=ScanInfo)

        try:
            self.assertEqual(
                manager.snapshot().setter_filters["filtered_mock"],
                ("missing_setter", "channel_A"),
            )
            self.assertEqual(
                window.setter_equipment_info["filtered_mock"],
                ["channel_A"],
            )
            self.assertEqual(
                window.getter_equipment_info["filtered_mock"],
                ["channel_B"],
            )
            self.assertEqual(
                window.channels.router_catalog()["filtered_mock"],
                {"readable": ["channel_B"], "writable": ["channel_A"]},
            )
        finally:
            window.shutdown_session()
            window.hide()
            window.deleteLater()
            self.app.processEvents()

    def test_close_confirmation_no_preserves_session_and_yes_tears_down(self):
        event = SimpleNamespace(
            accepted=False,
            ignored=False,
            accept=lambda: setattr(event, "accepted", True),
            ignore=lambda: setattr(event, "ignored", True),
        )

        with mock.patch.object(
            QtWidgets.QMessageBox,
            "question",
            return_value=QtWidgets.QMessageBox.StandardButton.No,
        ):
            self.window.closeEvent(event)

        self.assertTrue(event.ignored)
        self.assertFalse(event.accepted)
        self.assertFalse(self.window._session_shutdown_complete)
        self.assertIsNone(self.manager.teardown_report)

        event.accepted = False
        event.ignored = False
        with mock.patch.object(
            QtWidgets.QMessageBox,
            "question",
            return_value=QtWidgets.QMessageBox.StandardButton.Yes,
        ):
            self.window.closeEvent(event)

        self.assertFalse(event.accepted)
        self.assertTrue(event.ignored)
        result = self._wait_operation(self.window._shutdown_operation)
        self.assertTrue(result.succeeded)
        self.assertTrue(self.window._session_shutdown_complete)
        self.assertTrue(self.manager.teardown_report.succeeded)

    def test_close_timeout_refuses_device_teardown_and_ignores_event(self):
        event = SimpleNamespace(
            accepted=False,
            ignored=False,
            accept=lambda: setattr(event, "accepted", True),
            ignore=lambda: setattr(event, "ignored", True),
        )
        timeout = ScanListShutdownTimeoutError(10, ("scan thread 'A'",))

        with (
            mock.patch.object(
                QtWidgets.QMessageBox,
                "question",
                return_value=QtWidgets.QMessageBox.StandardButton.Yes,
            ),
            mock.patch.object(QtWidgets.QMessageBox, "critical") as critical,
            mock.patch.object(
                self.window.scanlist,
                "shutdown",
                side_effect=timeout,
            ),
        ):
            self.window.closeEvent(event)

        self.assertTrue(event.ignored)
        self.assertFalse(event.accepted)
        self.assertIsNone(self.manager.teardown_report)
        critical.assert_called_once()

    def test_failed_manager_teardown_is_not_marked_complete(self):
        failure = LifecycleFailure(
            "mock_device_1",
            "termination",
            "RuntimeError",
            "worker did not stop",
        )
        report = LifecycleReport("teardown_all", (failure,))

        with mock.patch.object(
            self.manager,
            "teardown_all",
            return_value=report,
        ):
            with self.assertRaises(DeviceLifecycleError):
                self.window.shutdown_session()

        self.assertFalse(self.window._session_shutdown_complete)
        self.assertIs(self.window._session_shutdown_report, report)

    def test_scan_lifecycle_methods_delegate_to_manager(self):
        manager = mock.Mock(shutdown_started=False)
        manager.stop_for_scan.return_value = SimpleNamespace(failures=())
        manager.start_after_scan.return_value = SimpleNamespace(failures=())
        manager.force_stop_all.return_value = SimpleNamespace(failures=())
        target = SimpleNamespace(
            device_manager=manager,
            shutting_down=False,
            channels=mock.Mock(),
            _report_lifecycle_failures=lambda _report: None,
            _raise_lifecycle_failures=lambda _report: None,
        )

        MainWindow.stop_equipments_for_scanning(target)
        MainWindow.force_stop_equipments(target)
        target.channels.stop_moves.assert_called_once_with(None)
        MainWindow.start_equipments(target)

        manager.stop_for_scan.assert_called_once_with()
        manager.force_stop_all.assert_called_once_with()
        manager.start_after_scan.assert_called_once_with()
        target.channels.allow_moves.assert_called_once_with(None)

    def test_scan_lifecycle_methods_delegate_selected_devices(self):
        manager = mock.Mock(shutdown_started=False)
        manager.stop_for_scan.return_value = SimpleNamespace(failures=())
        manager.start_after_scan.return_value = SimpleNamespace(failures=())
        manager.force_stop_for_scan.return_value = SimpleNamespace(failures=())
        target = SimpleNamespace(
            device_manager=manager,
            shutting_down=False,
            channels=mock.Mock(),
            _raise_lifecycle_failures=lambda _report: None,
        )
        selected = ("mock_device_1",)

        MainWindow.stop_equipments_for_scanning(target, selected)
        MainWindow.force_stop_equipments(target, selected)
        MainWindow.start_equipments(target, selected)

        manager.stop_for_scan.assert_called_once_with(selected)
        manager.force_stop_for_scan.assert_called_once_with(selected)
        manager.force_stop_all.assert_not_called()
        manager.start_after_scan.assert_called_once_with(selected)
        target.channels.stop_moves.assert_called_once_with(selected)
        target.channels.allow_moves.assert_called_once_with(selected)

    def test_disconnected_unused_mock_does_not_block_selected_scan_lifecycle(self):
        first = self.window.equips["mock_device_1"]
        second = self.window.equips["mock_device_2"]
        first.connect(address="MOCK::ONE::INSTR")
        self.assertTrue(first.logic.hardware.connected)
        self.assertFalse(second.logic.hardware.connected)

        stop_report = self.window.stop_equipments_for_scanning(("mock_device_1",))
        start_report = self.window.start_equipments(("mock_device_1",))

        self.assertTrue(stop_report.succeeded)
        self.assertTrue(start_report.succeeded)
        self.assertFalse(second.logic.hardware.connected)

        with self.assertRaises(DeviceLifecycleError):
            self.window.stop_equipments_for_scanning(("mock_device_2",))

    def test_scan_participants_cover_executable_physical_channels_only(self):
        pair = FakeArtificialPair()
        pair.original_channels = ("device_b_output", "device_a_output")
        main_window = SimpleNamespace(
            channel_service=FakeChannelService(
                ("device_b", "device_unused", "device_a", "device_c"),
                artificial=pair,
            )
        )

        def reference(kind, access, channel):
            return ScanChannelReference(kind, access, "level0", channel, "test")

        references = (
            reference("setter", "set", "device_a_output"),
            reference("getter", "get", "device_b_input"),
            reference("average_getter", "get", "device_c_input"),
            reference("manual_set_before", "set", "artificial_channel_n"),
            reference("getter", "get", "artificial_channel_E"),
            reference("setter", "set", "default_wait"),
            reference("plot_getter", "get", "device_unused_input"),
        )
        scan = SimpleNamespace(
            main_window=main_window,
            channel_references=lambda: references,
        )

        self.assertEqual(
            Scan._resolve_participating_device_ids(scan),
            ("device_b", "device_a", "device_c"),
        )

        getter_only = SimpleNamespace(
            main_window=main_window,
            channel_references=lambda: (
                reference("getter", "get", "artificial_channel_n"),
                reference("setter", "set", "default_count"),
            ),
        )
        # Reading an artificial channel reads its original channels.
        self.assertEqual(
            Scan._resolve_participating_device_ids(getter_only), ("device_b", "device_a")
        )

    def test_scan_has_no_generic_monitor_stop_path(self):
        self.assertFalse(hasattr(Scan, "_stop_all_equipment_monitors"))

    def test_scan_stop_and_cleanup_reuse_captured_participants(self):
        force_stop_calls = []
        scan = SimpleNamespace(
            main_window=SimpleNamespace(
                force_stop_equipments=lambda device_ids: force_stop_calls.append(
                    device_ids
                )
            ),
            _participating_device_ids=("device_a",),
            logic=SimpleNamespace(
                request_stop=lambda: force_stop_calls.append("request_stop"),
                stop_scan=False,
            ),
        )

        Scan._request_logic_stop(scan)

        # The engine knows of the stop before the devices are halted.
        self.assertEqual(force_stop_calls, ["request_stop", ("device_a",)])
        self.assertTrue(scan.logic.stop_scan)

        restart_calls = []
        errors = []
        finishes = []
        terminals = []
        resets = []
        channels = SimpleNamespace(
            scan_boundary=lambda: resets.append("refusals")
        )
        logic = SimpleNamespace(
            channels=channels,
            max_level=0,
            participating_device_ids=("device_a",),
            looping=lambda _level: (_ for _ in ()).throw(RuntimeError("scan failed")),
            reset_flags=lambda: resets.append("flags"),
            received_stop=False,
            sig_scan_error=SimpleNamespace(emit=errors.append),
            sig_scan_terminal=SimpleNamespace(emit=terminals.append),
            sig_scan_finished=SimpleNamespace(emit=lambda: finishes.append(True)),
            completed_points=2,
            total_points=3,
        )

        ScanLogic.scan(logic)

        self.assertEqual(restart_calls, [])
        self.assertEqual(len(errors), 1)
        self.assertEqual(terminals[0]["participating_device_ids"], ("device_a",))
        self.assertEqual(terminals[0]["completed_points"], 2)
        self.assertEqual(finishes, [True])

    def test_successful_scan_worker_emits_terminal_result(self):
        terminals = []
        logic = SimpleNamespace(
            channels=SimpleNamespace(scan_boundary=lambda: None),
            max_level=0,
            participating_device_ids=("device_a",),
            looping=lambda _level: None,
            reset_flags=lambda: None,
            sig_scan_error=SimpleNamespace(emit=lambda _message: None),
            sig_scan_terminal=SimpleNamespace(emit=terminals.append),
            sig_scan_finished=SimpleNamespace(emit=lambda: None),
            completed_points=3,
            total_points=3,
        )

        ScanLogic.scan(logic)

        self.assertIsNone(terminals[0]["error"])
        self.assertEqual(terminals[0]["participating_device_ids"], ("device_a",))
        self.assertEqual(terminals[0]["completed_points"], 3)

    def test_failed_stop_for_scan_is_surfaced_before_scan_logic_starts(self):
        failure = LifecycleFailure(
            "mock_device_1",
            "stop scan activity",
            "RuntimeError",
            "monitor still active",
        )
        report = LifecycleReport("stop_for_scan", (failure,))
        manager = mock.Mock(shutdown_started=False)
        manager.stop_for_scan.return_value = report
        lifecycle_target = SimpleNamespace(device_manager=manager)
        lifecycle_target._report_lifecycle_failures = lambda _report: None
        lifecycle_target._raise_lifecycle_failures = (
            lambda returned_report: MainWindow._raise_lifecycle_failures(
                lifecycle_target,
                returned_report,
            )
        )

        with self.assertRaises(DeviceLifecycleError):
            MainWindow.stop_equipments_for_scanning(lifecycle_target)

        probe_logic = SimpleNamespace(
            channels=None,
            started=False,
            reset_flags=lambda: None,
            initialize_scan_data=lambda _info: None,
            start=lambda: setattr(probe_logic, "started", True),
        )
        scan = self.window.scanlist.list_available.get_widgets()[0].scan
        original_logic = scan.logic
        original_main_window = scan.main_window
        original_focus = scan._focus_plot_tab_1_for_scan_start
        original_log_start = scan._start_new_scan_log_session
        try:
            scan.logic = probe_logic
            scan.main_window = SimpleNamespace(
                stop_equipments_for_scanning=lambda _device_ids: (_ for _ in ()).throw(
                    DeviceLifecycleError(report)
                ),
                start_equipments=lambda _device_ids: None,
            )
            scan._focus_plot_tab_1_for_scan_start = lambda **_kwargs: None
            scan._start_new_scan_log_session = lambda: None

            self.assertTrue(Scan._start_scan_now(scan))
            for _attempt in range(200):
                self.app.processEvents()
                if scan.outputs_finalized:
                    break
                QtCore.QThread.msleep(2)

            self.assertFalse(probe_logic.started)
            self.assertIsInstance(scan._last_start_error, DeviceLifecycleError)
            self.assertTrue(scan.outputs_finalized)
        finally:
            scan.logic = original_logic
            scan.main_window = original_main_window
            scan._focus_plot_tab_1_for_scan_start = original_focus
            scan._start_new_scan_log_session = original_log_start


class LauncherTests(unittest.TestCase):
    """The launcher's order of construction and shutdown, with every part
    faked: the Device Manager enters ZMeter as soon as it is shown."""

    def setUp(self):
        self.events = events = []
        self.manager = mock.Mock()
        self.manager.teardown_all.side_effect = lambda: (
            events.append("manager_teardown") or SimpleNamespace(failures=())
        )
        self.manager.force_stop_all.side_effect = lambda: (
            events.append("manager_force_stop") or SimpleNamespace(failures=())
        )

    def launch(self, *, load=None, construct=None, run=None, shutdown=None):
        """``start_zmeter.main([])``; each argument is called at its step and
        may raise."""
        events = self.events

        class FakeApplication:
            def __init__(self, argv):
                self.argv = list(argv)

            def arguments(self):
                return self.argv

            def quit(self):
                pass

            def exec(self):
                if run is not None:
                    run()
                return 0

        class FakeRuntimeServices:
            def shutdown(self):
                events.append("runtime_shutdown")
                return {}

        class FakeSignal:
            def connect(self, callback):
                self.emit = callback

        class FakeManagerWindow:
            def __init__(self):
                self.entered = FakeSignal()
                self.quit_requested = FakeSignal()

            def showMaximized(self):
                self.entered.emit()

            def isVisible(self):
                return True

        class FakeStart:
            has_working_file = True
            session = object()

            def __init__(self, _services, *, working_path, **_options):
                self.manager = manager
                self.working_path = working_path

            def read_working_file(self):
                return "config"

            def load(self, _config, *, progress):
                if load is not None:
                    load()

            def create_window(self):
                return FakeManagerWindow()

            def stop_watching(self):
                pass

            def close_window(self):
                pass

        class FakeMainWindow:
            def __init__(self, **kwargs):
                if construct is not None:
                    construct()
                events.append(("save_path", kwargs["save_path"]))

            def show(self):
                pass

            def setWindowTitle(self, title):
                events.append(("title", title))

            def shutdown_session(self, **_kwargs):
                events.append("window_shutdown")
                if shutdown is not None:
                    shutdown()

        manager = self.manager
        with (
            mock.patch.object(start_zmeter.QtWidgets, "QApplication", FakeApplication),
            mock.patch.object(start_zmeter, "StartupWindow", mock.Mock()),
            mock.patch.object(start_zmeter, "RuntimeServices", FakeRuntimeServices),
            mock.patch(
                "core.device_management.device_manager_start.DeviceManagerStart", FakeStart
            ),
            mock.patch.object(start_zmeter, "MainWindow", FakeMainWindow),
        ):
            return start_zmeter.main([])

    @staticmethod
    def failing(error):
        def fail():
            raise error

        return fail

    def test_a_misspelled_option_is_refused(self):
        self.assertIsNone(start_zmeter._parse_launch_options([]).profile)
        self.assertEqual(
            start_zmeter._parse_launch_options(["--profile", "lab.json"]).profile, Path("lab.json")
        )
        with redirect_stderr(StringIO()), self.assertRaises(SystemExit):
            start_zmeter._parse_launch_options(["--profle", "lab.json"])

    def test_a_normal_run_shuts_down_window_then_devices_then_runtimes(self):
        self.assertEqual(self.launch(), 0)
        self.assertEqual(self.events, [
            ("save_path", str(start_zmeter.REPOSITORY_ROOT / "data")),
            ("title", "Main Window"),
            "window_shutdown",
            "manager_teardown",
            "runtime_shutdown",
        ])

    def test_event_loop_failure_quiesces_window_before_manager_and_runtime(self):
        with self.assertRaisesRegex(RuntimeError, "event loop failed"):
            self.launch(run=self.failing(RuntimeError("event loop failed")))
        self.assertEqual(self.events[-3:], ["window_shutdown", "manager_teardown", "runtime_shutdown"])

    def test_window_construction_failure_still_releases_manager_then_runtime(self):
        with self.assertRaisesRegex(RuntimeError, "window construction failed"):
            self.launch(construct=self.failing(RuntimeError("window construction failed")))
        self.assertEqual(self.events, ["manager_teardown", "runtime_shutdown"])

    def test_device_load_failure_still_releases_manager_then_runtime(self):
        with self.assertRaisesRegex(RuntimeError, "load failed"):
            self.launch(load=self.failing(RuntimeError("load failed")))
        self.assertEqual(self.events, ["manager_teardown", "runtime_shutdown"])

    def test_unquiesced_event_loop_exit_skips_manager_and_runtime_teardown(self):
        with self.assertRaises(ScanListShutdownTimeoutError):
            self.launch(shutdown=self.failing(ScanListShutdownTimeoutError(1, ("scan thread",))))
        self.assertEqual(self.events[2:], ["window_shutdown", "manager_force_stop", "window_shutdown"])

    def test_a_failed_device_teardown_keeps_the_runtimes_alive(self):
        failure = LifecycleFailure("device", "termination", "RuntimeError", "still active")
        self.manager.teardown_all.side_effect = lambda: (
            self.events.append("manager_teardown") or LifecycleReport("teardown_all", (failure,))
        )
        with redirect_stderr(StringIO()) as stderr, self.assertRaisesRegex(RuntimeError, "construction"):
            self.launch(construct=self.failing(RuntimeError("window construction failed")))
        self.assertEqual(self.events, ["manager_teardown"])
        self.assertIn("Device shutdown warning", stderr.getvalue())

    def test_unexpected_window_shutdown_error_is_not_swallowed(self):
        with self.assertRaisesRegex(ValueError, "auxiliary close failed"):
            self.launch(shutdown=self.failing(ValueError("auxiliary close failed")))
        self.assertEqual(self.events[2:], ["window_shutdown"])


if __name__ == "__main__":
    unittest.main()
