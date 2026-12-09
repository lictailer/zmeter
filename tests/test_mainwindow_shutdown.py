"""MainWindow shutdown, activity reservations and the UI seal.

The device list is fixed after start (ADR 005), so the manager's only
operation is the final teardown; these tests keep its barrier unchanged.
"""

from __future__ import annotations

import os
import tempfile
import threading
import unittest
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest import mock


os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PyQt6 import QtCore, QtWidgets

import start_zmeter
from core.device_catalog import DeviceCatalogBusyError, DeviceCatalogError
from core.device_management import (
    DeviceMutationBusyError,
    DeviceUnavailableError,
)
from core.mainWindow import MainWindow
from core.scan import Scan
from core.scan_info import ScanInfo
from core.scanlist import (
    ManualSetItem,
    ScanList,
    ScanListShutdownInProgressError,
)
from core.queue_model import LiveQueueModel
from core.shared_runtime import RuntimeServices
from tests.excel_config_fixture import write_test_device_config


class MainWindowShutdownTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])

    def setUp(self):
        self.temp_directory = tempfile.TemporaryDirectory()
        self.services = RuntimeServices()
        self.config_path = write_test_device_config(
            Path(self.temp_directory.name) / "mock.xlsx"
        )
        self.profile, self.manager = start_zmeter.create_profile_session(
            self.services,
            self.config_path,
        )
        self.window = MainWindow(
            info=ScanInfo,
            save_path=self.temp_directory.name,
            backup_main_path=None,
            device_manager=self.manager,
        )

    def tearDown(self):
        try:
            if not self.window._session_shutdown_complete:
                self.window.shutdown_session(timeout_ms=5_000)
        finally:
            self.window.hide()
            self.window.deleteLater()
            for _ in range(4):
                self.app.processEvents()
            self.services.shutdown()
            self.temp_directory.cleanup()

    def _wait_operation(self, operation, timeout_ms=5_000):
        timer = QtCore.QElapsedTimer()
        timer.start()
        while not operation.done and timer.elapsed() < timeout_ms:
            self.app.processEvents(QtCore.QEventLoop.ProcessEventsFlag.AllEvents, 25)
            QtCore.QThread.msleep(1)
        self.assertTrue(
            operation.done,
            f"operation {operation.operation!r} did not finish in {timeout_ms} ms",
        )
        for _ in range(4):
            self.app.processEvents()
        return operation.result

    def test_scan_range_log_from_worker_is_marshalled_to_gui_thread(self):
        gui_thread_id = threading.get_ident()
        observed = []

        def observe(level, message):
            observed.append((threading.get_ident(), level, message))

        with mock.patch.object(
            self.window.scan_range_window,
            "append_log",
            side_effect=observe,
        ):
            worker = threading.Thread(
                target=self.window._log_scan_range,
                args=("WARNING", "worker log"),
            )
            worker.start()
            worker.join(1.0)
            self.assertFalse(worker.is_alive())
            deadline = QtCore.QDeadlineTimer(1_000)
            while not observed and not deadline.hasExpired():
                self.app.processEvents()
                QtCore.QThread.msleep(1)

        self.assertEqual(
            observed,
            [(gui_thread_id, "WARNING", "worker log")],
        )

    @staticmethod
    def _request(action, target=None, channel=None, value=None):
        return {
            "request_id": f"request-{action}",
            "source_device": "runtime-ui-test",
            "action": action,
            "target_device": target,
            "channel": channel,
            "value": value,
        }

    def test_scan_range_log_reports_load_summary_and_denied_write(self):
        initial_log = self.window.scan_range_window.log_plainTextEdit.toPlainText()
        self.assertIn("[INFO]", initial_log)
        self.assertIn("valid limit entries", initial_log)

        writes = []
        self.window.setter_equipment_info_for_scanning = {
            "guard": {"voltage": writes.append}
        }
        self.window.active_scan_range_limits = {("guard", "voltage"): (-1.0, 1.0)}
        system_log_before = self.window.system_log.toPlainText()
        self.window.write_info(2.0, "guard_voltage")

        self.assertEqual(writes, [])
        log_text = self.window.scan_range_window.log_plainTextEdit.toPlainText()
        self.assertIn("[WARNING]", log_text)
        self.assertIn("Denied write 'guard_voltage'=2.0", log_text)
        self.assertIn("outside [-1.0, 1.0]", log_text)
        self.assertEqual(
            self.window.system_log.toPlainText(),
            system_log_before,
        )

    def test_router_lease_spans_catalog_lookup_and_response_construction(self):
        observations = []
        original_catalog = self.window.get_device_channel_catalog
        original_success = self.window.command_router._make_success_response

        def catalog_probe():
            observations.append(self.manager.operation_blockers())
            return original_catalog()

        def response_probe(**kwargs):
            observations.append(self.manager.operation_blockers())
            return original_success(**kwargs)

        with (
            mock.patch.object(
                self.window,
                "get_device_channel_catalog",
                side_effect=catalog_probe,
            ),
            mock.patch.object(
                self.window.command_router,
                "_make_success_response",
                side_effect=response_probe,
            ),
        ):
            response = self.window.command_router.route_command(
                self._request("list_catalog")
            )

        self.assertTrue(response["ok"])
        self.assertEqual(len(observations), 2)
        for blockers in observations:
            self.assertTrue(
                any("in-flight session call" in blocker for blocker in blockers),
                blockers,
            )
        self.assertFalse(
            any(
                "in-flight session call" in blocker
                for blocker in self.manager.operation_blockers()
            )
        )

    def test_public_snapshot_apply_rejects_missing_and_spoofed_records(self):
        authoritative = self.manager.snapshot()
        with self.assertRaises(DeviceCatalogError):
            self.window.apply_device_snapshot(
                replace(authoritative, records=())
            )

        first, *remaining = authoritative.records
        spoofed = replace(
            authoritative,
            records=(
                replace(first, generation=first.generation + 100),
                *remaining,
            ),
        )
        with self.assertRaises(DeviceCatalogError):
            self.window.apply_device_snapshot(spoofed)

    def test_shutdown_seal_rejects_programmatic_catalog_and_editor_changes(self):
        self.window._session_shutdown_in_progress = True
        try:
            with self.assertRaises(DeviceCatalogBusyError):
                self.window.apply_device_snapshot(self.manager.snapshot())
            with self.assertRaises(DeviceCatalogBusyError):
                self.window.preflight_artificial_channel_config(
                    original_channel_x_name="mock_device_1_channel_A",
                    original_channel_y_name="mock_device_2_channel_A",
                    artificial_channel_x_name="n",
                    artificial_channel_y_name="E",
                )
        finally:
            self.window._session_shutdown_in_progress = False

    def test_scan_reservation_precedes_device_stop_and_releases_on_start_failure(self):
        scan = self.window.scanlist.list_available.get_widgets()[0].scan
        observations = []

        def fail_stop(_device_ids):
            observations.append(self.manager.operation_blockers())
            raise RuntimeError("injected stop failure")

        with (
            mock.patch.object(scan, "_focus_plot_tab_1_for_scan_start"),
            mock.patch.object(scan, "_start_new_scan_log_session"),
            mock.patch.object(
                self.window,
                "stop_equipments_for_scanning",
                side_effect=fail_stop,
            ),
            mock.patch.object(scan.logic, "start") as logic_start,
        ):
            self.assertTrue(Scan._start_scan_now(scan))
            for _attempt in range(200):
                self.app.processEvents(
                    QtCore.QEventLoop.ProcessEventsFlag.AllEvents, 10
                )
                if scan.outputs_finalized:
                    break
                QtCore.QThread.msleep(2)

        logic_start.assert_not_called()
        self.assertIsInstance(scan._last_start_error, RuntimeError)
        self.assertEqual(len(observations), 1)
        self.assertTrue(
            any("scan activity" in blocker for blocker in observations[0]),
            observations[0],
        )
        self.assertFalse(
            any(
                "scan activity" in blocker
                for blocker in self.manager.operation_blockers()
            )
        )
        self.assertIsNone(scan._runtime_activity_reservation)

    def test_shutdown_refusal_for_session_lease_has_no_ui_side_effect(self):
        entered = threading.Event()
        release = threading.Event()
        thread_errors = []

        def hold_session():
            try:
                with self.manager.session_call():
                    entered.set()
                    release.wait(5)
            except Exception as exc:
                thread_errors.append(exc)

        worker = threading.Thread(target=hold_session, daemon=True)
        worker.start()
        self.assertTrue(entered.wait(2))
        try:
            with (
                mock.patch.object(self.window.scanlist, "shutdown") as scan_shutdown,
                mock.patch.object(
                    self.window.artificial_channel_2d, "close"
                ) as artificial_close,
                mock.patch.object(
                    self.window.scan_range_window, "close"
                ) as range_close,
            ):
                with self.assertRaises(DeviceMutationBusyError):
                    self.window._start_async_shutdown()
            scan_shutdown.assert_not_called()
            artificial_close.assert_not_called()
            range_close.assert_not_called()
            self.assertFalse(self.window._session_shutdown_in_progress)
            self.assertFalse(self.window.scanlist._shutdown_sealed)
            self.assertIsNone(self.window._shutdown_guard)
        finally:
            release.set()
            worker.join(2)
        self.assertFalse(worker.is_alive())
        self.assertEqual(thread_errors, [])

    def test_shutdown_ui_seal_failure_precedes_every_irreversible_side_effect(self):
        with (
            mock.patch.object(self.window.scanlist, "shutdown") as scan_shutdown,
            mock.patch.object(
                self.window.artificial_channel_2d, "close"
            ) as artificial_close,
            mock.patch.object(
                self.window.scan_range_window, "close"
            ) as range_close,
            mock.patch.object(
                self.window,
                "_set_ui_sealed",
                side_effect=RuntimeError("injected shutdown seal failure"),
            ),
        ):
            with self.assertRaisesRegex(RuntimeError, "shutdown seal failure"):
                self.window._start_async_shutdown()

        scan_shutdown.assert_not_called()
        artificial_close.assert_not_called()
        range_close.assert_not_called()
        self.assertFalse(self.window._session_shutdown_in_progress)
        self.assertIsNone(self.window._shutdown_guard)
        retry_probe = self.manager.reserve_activity("test", "retry admission")
        retry_probe.release()

    def test_failed_shutdown_does_not_undo_scanlist_shutdown_seal(self):
        scans = tuple(
            item.scan for item in self.window.scanlist.iter_scan_items()
        )
        self.window.scanlist.set_ui_sealed(
            True,
            "application shutdown",
        )
        self.window.scanlist._shutdown_sealed = True
        try:
            self.window.scanlist.set_ui_sealed(False)
            self.assertFalse(self.window.scanlist.isEnabled())
            self.assertTrue(
                all(scan._shutdown_requested for scan in scans)
            )
            self.assertIn(
                "scan-list shutdown retry pending",
                self.window.manager_operation_blockers(),
            )
        finally:
            self.window.scanlist._shutdown_sealed = False
            self.window.scanlist.setEnabled(True)
            for scan in scans:
                scan._shutdown_requested = False
                scan.setEnabled(True)

    def test_async_teardown_dispatch_failure_keeps_admission_closed_until_retry(self):
        guarded_setter = self.window.setter_equipment_info_for_scanning[
            "mock_device_1"
        ]["channel_A"]
        original_thread_start = QtCore.QThread.start
        starts = 0

        def fail_first_thread_start(thread):
            nonlocal starts
            starts += 1
            if starts == 1:
                raise RuntimeError("injected teardown thread start failure")
            return original_thread_start(thread)

        with (
            mock.patch.object(
                QtCore.QThread,
                "start",
                new=fail_first_thread_start,
            ),
            mock.patch.object(QtWidgets.QMessageBox, "critical") as critical,
        ):
            operation = self.window._start_async_shutdown()
            failed = self._wait_operation(operation)

        self.assertFalse(failed.succeeded)
        self.assertFalse(failed.committed)
        critical.assert_called_once()
        retained_guard = self.window._shutdown_guard
        self.assertIsNotNone(retained_guard)
        self.assertFalse(retained_guard.released)
        self.assertTrue(self.window._shutdown_retry_required)
        self.assertTrue(self.window.scanlist._shutdown_sealed)
        self.assertTrue(self.window.scanlist._shutdown_complete)
        self.assertTrue(self.window.scanlist.ui_sealed)
        self.assertTrue(self.window._ui_seal_widget_states)
        self.assertIn(
            "application shutdown retry required",
            self.window.manager_operation_blockers(),
        )
        with self.assertRaises(DeviceUnavailableError):
            with self.manager.session_call():
                pass
        with self.assertRaises(DeviceUnavailableError):
            self.manager.reserve_activity("test", "late activity")
        with self.assertRaises(DeviceUnavailableError):
            guarded_setter(1.0)
        with self.assertRaises(DeviceCatalogBusyError):
            self.window.apply_device_snapshot(self.manager.snapshot())

        with (
            mock.patch.object(
                self.manager,
                "begin_shutdown",
                wraps=self.manager.begin_shutdown,
            ) as begin_shutdown,
            mock.patch.object(
                self.manager,
                "teardown_all_async",
                wraps=self.manager.teardown_all_async,
            ) as teardown,
        ):
            retry = self.window._start_async_shutdown()
            retried = self._wait_operation(retry)

        begin_shutdown.assert_not_called()
        self.assertIs(teardown.call_args.args[0], retained_guard)
        self.assertTrue(retried.succeeded)
        self.assertTrue(self.window._session_shutdown_complete)
        self.assertFalse(self.window._shutdown_retry_required)
        self.assertIsNone(self.window._shutdown_guard)

    def test_sync_teardown_failure_keeps_admission_closed_until_retry(self):
        guarded_setter = self.window.setter_equipment_info_for_scanning[
            "mock_device_1"
        ]["channel_A"]
        with mock.patch.object(
            self.manager,
            "teardown_all",
            side_effect=RuntimeError("injected synchronous teardown failure"),
        ):
            with self.assertRaisesRegex(RuntimeError, "synchronous teardown failure"):
                self.window.shutdown_session()

        retained_guard = self.window._shutdown_guard
        self.assertIsNotNone(retained_guard)
        self.assertFalse(retained_guard.released)
        self.assertTrue(self.window._shutdown_retry_required)
        self.assertTrue(self.window.scanlist._shutdown_sealed)
        self.assertTrue(self.window.scanlist._shutdown_complete)
        self.assertTrue(self.window.scanlist.ui_sealed)
        self.assertTrue(self.window._ui_seal_widget_states)
        self.assertIn(
            "application shutdown retry required",
            self.window.manager_operation_blockers(),
        )
        with self.assertRaises(DeviceUnavailableError):
            guarded_setter(1.0)
        with self.assertRaises(DeviceCatalogBusyError):
            self.window.preflight_artificial_channel_config(
                original_channel_x_name="mock_device_1_channel_A",
                original_channel_y_name="mock_device_2_channel_A",
                artificial_channel_x_name="n",
                artificial_channel_y_name="E",
            )

        with mock.patch.object(
            self.manager,
            "begin_shutdown",
            wraps=self.manager.begin_shutdown,
        ) as begin_shutdown:
            report = self.window.shutdown_session()

        begin_shutdown.assert_not_called()
        self.assertTrue(report.succeeded)
        self.assertTrue(self.window._session_shutdown_complete)
        self.assertFalse(self.window._shutdown_retry_required)
        self.assertIsNone(self.window._shutdown_guard)

    def test_active_queue_reservation_is_quiesced_before_async_teardown(self):
        reservation = self.manager.reserve_activity("queue", "test queue")
        original_shutdown = self.window.scanlist.shutdown

        def quiesce_queue(*, timeout_ms):
            reservation.release()
            return original_shutdown(timeout_ms=timeout_ms)

        with mock.patch.object(
            self.window.scanlist,
            "shutdown",
            side_effect=quiesce_queue,
        ) as scan_shutdown:
            operation = self.window._start_async_shutdown()
            result = self._wait_operation(operation)

        self.assertTrue(result.succeeded)
        scan_shutdown.assert_called_once()
        self.assertTrue(self.window._session_shutdown_complete)


class ManualSealTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])

    def test_queued_manual_slot_refuses_after_shutdown_seal(self):
        scan_list = SimpleNamespace(
            _shutdown_sealed=False,
            ui_sealed=False,
            _log_warning=mock.Mock(),
        )
        main_window = SimpleNamespace(
            scanlist=scan_list,
            reserve_runtime_activity=mock.Mock(),
            write_info=mock.Mock(),
        )
        item = ManualSetItem("default_wait", 0.0, main_window=main_window)
        try:
            QtCore.QTimer.singleShot(0, item._start_manual_set_from_queue)
            scan_list._shutdown_sealed = True
            self.app.processEvents()
            main_window.reserve_runtime_activity.assert_not_called()
            main_window.write_info.assert_not_called()
            scan_list._log_warning.assert_called_once()
            self.assertIsInstance(
                item._manual_start_error,
                ScanListShutdownInProgressError,
            )
        finally:
            item.deleteLater()
            self.app.processEvents()

    def test_queue_reservation_releases_on_prestart_setup_failure(self):
        reservation = mock.Mock()
        logic = SimpleNamespace(
            isRunning=lambda: False,
            reset_control_flags=mock.Mock(
                side_effect=RuntimeError("injected queue setup failure")
            ),
            start=mock.Mock(),
        )
        queue_model = LiveQueueModel()
        queue_model.add_pending(object())
        target = SimpleNamespace(
            _shutdown_sealed=False,
            _ui_sealed=False,
            logic=logic,
            queue_model=queue_model,
            main_window=SimpleNamespace(
                reserve_runtime_activity=mock.Mock(return_value=reservation)
            ),
            _queue_activity_reservation=None,
            _queue_run_started=False,
            _queue_completion_delivered=True,
            _queue_start_problems=mock.Mock(return_value=[]),
            _log_warning=mock.Mock(),
            _log_info=mock.Mock(),
        )

        with self.assertRaisesRegex(RuntimeError, "queue setup failure"):
            ScanList.start_queue(target)

        reservation.release.assert_called_once_with()
        logic.start.assert_not_called()
        self.assertIsNone(target._queue_activity_reservation)
