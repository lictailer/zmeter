import inspect
import json
import os
import re
import sys
import time
from copy import deepcopy
from contextlib import nullcontext
from dataclasses import dataclass, replace

import numpy as np
from PyQt6 import QtWidgets, uic, QtCore, QtGui

from zcore.channels import WriteSource
from zcore.channels.artificial import artificial_provider
from zcore.channels.providers import LegacyProvider, RunnerProvider
from zcore.channels.service import ChannelService
from zcore.channels.shift_compensation.logic import (
    GROUPS as SHIFT_COMPENSATION_GROUPS,
    SOURCE_GROUP as SHIFT_COMPENSATION_SOURCE_GROUP,
    TARGET_GROUP as SHIFT_COMPENSATION_TARGET_GROUP,
    ShiftCompensationLogic,
    compensation_providers,
)
from zcore.channels.system import SystemDevice
from zcore.events import LogEntry
from zcore.scan_settings import scan_limits
from zcore.session import DeviceStatus
from zui.bridge.facade import LogicFacade
from zui.device_log import append_device_log, configure_device_log

from .device_catalog import (
    DeviceCatalogBusyError,
    DeviceCatalogError,
    DeviceCatalogReferenceError,
    DeviceCatalogRollbackError,
    DeviceCatalogSnapshot,
)
from .device_management.channel_info import discover_logic_channels
from .device_management.scan_range_limits import (
    SCAN_RANGE_CONFIG_FILENAME,
    parse_scan_range_entries,
)
from .device_management import (
    DeviceLifecycleError,
    DeviceManagerError,
    DeviceSnapshot,
    StartupDeviceStatus,
    StartupReport,
)

from .plot_config import configure_pyqtgraph
from .scan_hooks import ScanHooks
from .scan_info import ScanInfo
from .scanlist import (
    ScanList,
    ScanListShutdownStopError,
    ScanListShutdownTimeoutError,
)
from .artificial_channel_logic import ArtificialChannelLogic
from .artificial_channel_2d_main import ArtificialChannel2D
from .device_command_router import DeviceCommandRouter
from .scan_range_main import ScanRangeWindow
from .setup_capture.controller import SetupCaptureController
from .setup_capture.widgets import SetupCaptureDialog
from .slack_notify.notifier import SlackNotifier
from .slack_notify.scan_hook import register_slack_scan_hook
from .slack_notify.settings import SlackTokenStore
from .slack_notify.widgets import SlackPanel
from .array_getters import ArrayCatalog, array_getter_specs

configure_pyqtgraph()


@dataclass(frozen=True, slots=True)
class _PreparedDeviceCatalogUpdate:
    """Side-effect-free UI plan tied to one exact manager generation."""

    operation: str
    device_id: str
    base_generation: int
    proposed_generation: int
    base_catalog_snapshot: DeviceCatalogSnapshot
    proposed_device_snapshot: DeviceSnapshot
    staged_catalog_snapshot: DeviceCatalogSnapshot


class _NullActivityReservation:
    def release(self):
        return None

    def __enter__(self):
        return self

    def __exit__(self, _error_type, _error, _traceback):
        self.release()
        return False


#Select Virtual Environment under zmeter_venv\.venv\Scripts\python.exe
class MainWindow(QtWidgets.QWidget):
    sig_system_message = QtCore.pyqtSignal(str, str)
    sig_scan_range_log = QtCore.pyqtSignal(str, str)
    SCAN_RANGE_CONFIG_FILENAME = SCAN_RANGE_CONFIG_FILENAME
    SYSTEM_LOG_LEVELS = frozenset({"INFO", "WARNING", "ERROR"})

    def __init__(
        self,
        info=None,
        save_path=None,
        backup_main_path=None,
        equips=None,
        equips_set_channels=None,
        equips_get_channels=None,
        device_manager=None,
        startup_report=None,
        device_session=None,
        device_channels=None,
        device_config_path=None,
    ):
        super().__init__()
        uic.loadUi(r"core/ui/mainwindow.ui", self)
        configure_device_log(self.system_log)
        self.sig_system_message.connect(self._append_system_message)
        self.sig_scan_range_log.connect(self._append_scan_range_log)
        self.info = info
        self.startup_report = startup_report
        # The Session of a Device Manager start (ADR 005); None for the
        # workbook start. Its list is frozen; its statuses stay current.
        self.device_session = device_session
        # Device Manager start: the scan channels of a device (scan settings
        # popup) and the working file that scan range changes are saved to.
        self.device_channels = device_channels
        self.device_config_path = device_config_path
        if device_session is None:
            self._render_startup_report(startup_report)
        else:
            self._render_session_start(device_session)
        
        # ------------------------------------------------------------
        # Configuration previously hard-coded here is now supplied via
        # the constructor arguments so that users can customise the
        # application without editing this file.  See `start_zmeter.py`.

        # Paths
        if save_path is None:
            save_path = os.path.join(os.getcwd(), "data")
        self.save_path = save_path

        if backup_main_path is None:
            self.backup_bool = False
        else:
            self.backup_bool = True
            self.backup_main_path = backup_main_path

        # Reflect the paths in the UI elements that were generated by
        # QtDesigner.
        self.ppt_path.setPlainText(os.path.join(self.save_path, "log.pptx"))
        self.save_info_path.setPlainText(self.save_path)

        # Keep a live alias used by Scan._backup_subfolder(), so user edits in
        # the UI are always read at save time.
        self.backup_path = self.backup_Path
        if self.backup_bool:
            default_backup_path = os.path.join(
                self.backup_main_path, os.path.basename(os.getcwd())
            )
            self.backup_Path.setPlainText(default_backup_path)

        # Equipment instances normally come from the manager's snapshot; the
        # device list is fixed once the profile loads. Legacy constructor
        # dictionaries remain available only to standalone tests and scripts.
        self.device_manager = device_manager
        if device_manager is not None:
            if any(
                value is not None
                for value in (
                    equips,
                    equips_set_channels,
                    equips_get_channels,
                )
            ):
                raise ValueError(
                    "device_manager cannot be combined with legacy equipment arguments"
                )
            initial_device_snapshot = device_manager.snapshot()
        else:
            initial_device_snapshot = DeviceSnapshot(
                profile_name="legacy",
                records=(),
                equipment=equips if equips is not None else {},
                setter_filters=(
                    equips_set_channels if equips_set_channels is not None else {}
                ),
                getter_filters=(
                    equips_get_channels if equips_get_channels is not None else {}
                ),
            )
        self._applied_device_snapshot = initial_device_snapshot
        self.equips = dict(initial_device_snapshot.equipment)
        self.equips_set_channels = dict(initial_device_snapshot.setter_filters)
        self.equips_get_channels = dict(initial_device_snapshot.getter_filters)
        self._session_shutdown_in_progress = False
        self._session_shutdown_complete = False
        self._session_shutdown_report = None
        self._shutdown_operation = None
        self._shutdown_guard = None
        self._shutdown_retry_required = False
        self._submitting_manager_teardown = False
        self._async_shutdown_result_handled = False
        self._catalog_mutation_in_progress = False
        self._manager_operation = None
        self._ui_seal_widget_states = ()
        self._scan_activity_reservations = []
        # ------------------------------------------------------------

        # {equipment name (e.g. lockin_0) : {variable name : set method},....}
        self.setter_equipment_info_for_scanning = {}
        # {equipment name (e.g. lockin_0) : {variable name : get method},....}
        self.getter_equipment_info_for_scanning = {}
        # {equipment(lockin_0) : [list of variable name]}
        self.setter_equipment_info = {}
        # {equipment : [list of variable name]}
        self.getter_equipment_info = {}
        # Array getters (spectra, frames): shape and axes per scan channel.
        self.array_catalog = ArrayCatalog(self._resolve_array_channel)
        self.device_channel_catalog = {}
        self.scan_range_limits = {}
        self.active_scan_range_limits = {}
        self._force_stop_requested = False
        self.scan_range_limits_path = (
            self._default_scan_range_limits_path()
            if device_session is None
            else str(device_config_path or "")
        )
        # Every channel read and write goes through the channel service
        # (ADR 006); write_info and read_info forward to it. It owns the
        # newest value of each channel written or read (and the scan setup
        # snapshots). The legacy provider reads the catalog maps at every
        # call, because a catalog change replaces them.
        self.channel_service = ChannelService(
            LegacyProvider(
                lambda: self.setter_equipment_info_for_scanning,
                lambda: self.getter_equipment_info_for_scanning,
            ),
            scan_limits=lambda: self.active_scan_range_limits,
            on_scan_limit_refusal=lambda message: self._log_scan_range("WARNING", message),
        )
        self.channel_value_record = self.channel_service.record

        # Called after every finished scan; Slack is the first hook.
        self.scan_hooks = ScanHooks()
        # Slack messages; the default_slack_notification setter needs it.
        self.slack_notifier = SlackNotifier(log=self.log_system_message, parent=self)
        register_slack_scan_hook(self.scan_hooks, self.slack_notifier)
        # The system device (default_wait, default_count,
        # default_slack_notification) and the declarative devices' Runners
        # serve their channels in the channel service (ADR 006, PR 13).
        self.system_device = SystemDevice(self.slack_notifier.channel_written)
        self.channel_service.add_provider(self.system_device)
        self.channel_service.add_provider(
            RunnerProvider(
                self._declarative_runners,
                lambda: self.setter_equipment_info_for_scanning,
                lambda: self.getter_equipment_info_for_scanning,
                guard=self._guarded_device_call,
            )
        )

        self.make_equipment_info()
        self.setup_default_channel_info()
        self.setup_artificial_channel_info()
        self.setup_shift_compensation_info()
        self._catalog_snapshot = self._capture_current_catalog_snapshot(
            initial_device_snapshot.profile_name
        )
        self.device_channel_catalog = self._mutable_router_catalog(
            self._catalog_snapshot
        )
        self.command_router = DeviceCommandRouter(main_window=self, parent=self)
        self.inject_command_router_metadata()
        self.command_router.publish_catalog(self.device_channel_catalog)

        self.setup_capture = SetupCaptureController(main_window=self, parent=self)
        self.setup_capture_button = QtWidgets.QPushButton("Setup capture")
        self.setup_capture_button.setToolTip(
            "API key, model, experiment description and lab-context files "
            "for the setup questionnaire"
        )
        self.open_button_layout.addWidget(self.setup_capture_button)
        self.setup_capture_button.clicked.connect(self.open_setup_capture_dialog)
        self.shift_compensation_button = QtWidgets.QPushButton("Shift compensation")
        self.shift_compensation_button.setToolTip(
            "Fit channel-to-channel shift mappings and publish compensated "
            "scan channels"
        )
        self.open_button_layout.addWidget(self.shift_compensation_button)
        self.shift_compensation_button.clicked.connect(
            self.open_shift_compensation_window
        )
        self.slack_token_store = SlackTokenStore()
        self.slack_panel = SlackPanel(
            self.slack_notifier, self.slack_token_store, parent=self
        )
        self.slack_label = QtWidgets.QLabel("Slack")
        self.gridLayout.addWidget(self.slack_label, 4, 0)
        self.gridLayout.addWidget(self.slack_panel, 4, 1)

        self.scanlist = ScanList(
            info=self.info,
            setter_equipment_info=self.setter_equipment_info,
            main_window=self,
            getter_equipment_info=self.getter_equipment_info,
        )
        self.scanlist.show()
        self.scanlist.setWindowTitle("Scan List")
        self.scan_list_button.clicked.connect(self.open_scan_list_window_clicked)
        self.scan_range_button.clicked.connect(self.open_scan_range_window_clicked)
        if device_session is None:
            self.scan_range_window = ScanRangeWindow(
                limits_path=self.scan_range_limits_path,
                on_reload_clicked=self.reload_scan_range_limits,
                parent=None,
            )
        else:
            # Device Manager start: scan ranges live in the device config
            # (ADR 005); the window lists the devices and opens each one's
            # scan settings popup (ticks read-only after Enter ZMeter).
            from zui.device_manager import ScanRangeListWindow

            self.scan_range_window = ScanRangeListWindow(
                device_session,
                channel_info=self._session_device_channels,
                busy=self._scan_range_change_blockers,
                apply=self.apply_session_scan_ranges,
                config_path=self.scan_range_limits_path,
                parent=None,
            )
        self.update_serial_counter()              # set it once on start-up
        self.reload_scan_range_limits()

        if not hasattr(self, "devices_grid_layout"):
            # Backward-compatible fallback for older UI files.
            self.devices_grid_layout = QtWidgets.QGridLayout()
            self.horizontalLayout_3.addLayout(self.devices_grid_layout)

        self.devices_grid_layout.setHorizontalSpacing(6)
        self.devices_grid_layout.setVerticalSpacing(4)

        self.open_equipment_buttons = []
        self._equipment_buttons_by_label = {}
        self._equipment_button_windows = {}
        initial_button_plan = self._prepare_device_button_reconciliation(self.equips)
        self._commit_device_button_reconciliation(initial_button_plan)
        self._finalize_device_button_reconciliation(initial_button_plan)
        self._configure_device_manager_shutdown_hooks()

    def log_system_message(self, level, message) -> bool:
        """Queue one concise application-level message for the System Log."""

        normalized_level = str(level).strip().upper()
        if normalized_level not in self.SYSTEM_LOG_LEVELS:
            raise ValueError(
                "system log level must be INFO, WARNING, or ERROR"
            )
        normalized_message = re.sub(r"\s+", " ", str(message)).strip()
        if not normalized_message:
            return False
        self.sig_system_message.emit(normalized_level, normalized_message)
        return True

    @QtCore.pyqtSlot(str, str)
    def _append_system_message(self, level: str, message: str) -> None:
        append_device_log(self.system_log, level, message)

    def _render_session_start(self, session) -> None:
        """Enter ZMeter from the Device Manager: one line for the list and
        one warning line for every device that is not connected."""
        names = tuple(session.names)
        self.log_system_message(
            "INFO",
            f"Started from the Device Manager with {len(names)} device(s); the device list is fixed for this session.",
        )
        unconnected = tuple(session.unconnected_names())
        if unconnected:
            self.log_system_message(
                "WARNING",
                f"Not connected at Enter ZMeter: {', '.join(unconnected)}. Connect them from their panels if needed.",
            )

    def _render_startup_report(self, report) -> None:
        if report is None:
            self.log_system_message(
                "INFO",
                "Application started without a profile startup report.",
            )
            return
        if not isinstance(report, StartupReport):
            raise TypeError("startup_report must be StartupReport or None")

        labels = {
            StartupDeviceStatus.READY: (
                "INFO",
                "READY",
                "ready for manual connection",
            ),
            StartupDeviceStatus.CONNECTED: (
                "INFO",
                "CONNECTED",
                "connected",
            ),
            StartupDeviceStatus.PENDING: (
                "INFO",
                "PENDING",
                "connection request issued; check the device panel",
            ),
            StartupDeviceStatus.CONNECTION_FAILED: (
                "WARNING",
                "FAILED",
                "connection failed; manual retry is available",
            ),
            StartupDeviceStatus.CONSTRUCTION_SKIPPED: (
                "ERROR",
                "SKIPPED",
                "device construction failed; no panel was created",
            ),
        }
        self.log_system_message(
            "INFO",
            f"Profile '{report.profile_name}' loaded.",
        )
        for result in report.results:
            if result.status is StartupDeviceStatus.DISABLED:
                continue
            level, label, detail = labels[result.status]
            self.log_system_message(
                level,
                f"Startup [{label}] {result.device_id} "
                f"({result.driver_id}): {detail}.",
            )

        disabled = report.count(StartupDeviceStatus.DISABLED)
        enabled = len(report.results) - disabled
        self.log_system_message(
            "INFO",
            "Startup summary: "
            f"configured={len(report.results)}, enabled={enabled}, "
            f"disabled={disabled}, "
            f"connected={report.count(StartupDeviceStatus.CONNECTED)}, "
            f"pending={report.count(StartupDeviceStatus.PENDING)}, "
            f"failed={report.count(StartupDeviceStatus.CONNECTION_FAILED)}, "
            f"skipped={report.count(StartupDeviceStatus.CONSTRUCTION_SKIPPED)}, "
            f"manual={report.count(StartupDeviceStatus.READY)}.",
        )

    def _configure_device_manager_shutdown_hooks(self):
        manager = self.device_manager
        if manager is None:
            return

        configure = getattr(manager, "set_shutdown_hooks", None)
        if callable(configure):
            configure(
                blockers=self.manager_operation_blockers,
                seal=self.begin_manager_operation,
                unseal=self.finish_manager_operation,
            )

        signal = getattr(manager, "sig_operation_finished", None)
        if signal is not None and hasattr(signal, "connect"):
            signal.connect(self._on_manager_operation_finished)

    def begin_manager_operation(self, operation):
        """Synchronously seal every direct UI/device entry point.

        The only manager operation is the final teardown; the shutdown path
        has normally sealed the UI already, so this binds the operation to it.
        """

        if self._manager_operation is not None:
            raise DeviceCatalogBusyError(("device teardown in progress",))
        self._manager_operation = operation
        description = str(getattr(operation, "operation", "device teardown"))
        try:
            self._set_ui_sealed(True, description)
        except Exception:
            self._manager_operation = None
            raise

    def finish_manager_operation(self, result):
        """Release the operation; the UI stays sealed after a teardown."""

        del result
        self._manager_operation = None

    @QtCore.pyqtSlot(object)
    def _on_manager_operation_finished(self, result):
        if str(getattr(result, "operation", "")) == "teardown_all":
            self._finish_async_shutdown(result)

    def _set_ui_sealed(self, sealed, reason="", result=None):
        sealed = bool(sealed)
        scanlist = getattr(self, "scanlist", None)
        if sealed:
            if self._ui_seal_widget_states:
                return
            states = []
            scanlist_sealed = False
            try:
                if scanlist is not None:
                    scanlist.set_ui_sealed(True, reason)
                    scanlist_sealed = True
                labels_by_widget_id = {
                    id(widget): label for label, widget in self.equips.items()
                }
                labels_by_button_id = {
                    id(button): label
                    for label, button in self._equipment_buttons_by_label.items()
                }
                widgets = (
                    *self.equips.values(),
                    *self.open_equipment_buttons,
                    getattr(self, "artificial_channel_2d", None),
                    getattr(self, "shift_compensation_window", None),
                    getattr(self, "scan_range_window", None),
                    getattr(self, "artificialChanne2D_button", None),
                    getattr(self, "shift_compensation_button", None),
                    getattr(self, "scan_list_button", None),
                    getattr(self, "scan_range_button", None),
                )
                seen = set()
                for widget in widgets:
                    if widget is None or id(widget) in seen:
                        continue
                    seen.add(id(widget))
                    device_label = labels_by_widget_id.get(
                        id(widget),
                        labels_by_button_id.get(id(widget)),
                    )
                    states.append(
                        (widget, widget.isEnabled(), device_label)
                    )
                    widget.setEnabled(False)
            except Exception as seal_error:
                rollback_failures = []
                for widget, was_enabled, _device_label in reversed(states):
                    try:
                        widget.setEnabled(was_enabled)
                    except Exception as restore_error:
                        if "wrapped C/C++ object" not in str(restore_error):
                            rollback_failures.append(restore_error)
                if scanlist_sealed:
                    try:
                        scanlist.set_ui_sealed(False)
                    except Exception as restore_error:
                        rollback_failures.append(restore_error)
                if rollback_failures:
                    details = "; ".join(
                        f"{type(error).__name__}: {error}"
                        for error in rollback_failures
                    )
                    raise RuntimeError(
                        "UI seal failed and rollback was "
                        f"incomplete: {details}"
                    ) from seal_error
                raise
            self._ui_seal_widget_states = tuple(states)
            return

        states = self._ui_seal_widget_states
        self._ui_seal_widget_states = ()
        manager_snapshot = getattr(result, "snapshot", None)
        if manager_snapshot is None and self.device_manager is not None:
            manager_snapshot = self.device_manager.snapshot()
        safe_device_labels = set()
        for record in getattr(manager_snapshot, "records", ()):
            state = str(getattr(getattr(record, "state", None), "value", getattr(record, "state", "")))
            if state not in {"error", "removing", "removed", "quarantined"}:
                safe_device_labels.add(str(record.device_id))
        restore_failures = []
        for widget, was_enabled, device_label in states:
            if device_label is not None and device_label not in safe_device_labels:
                continue
            try:
                widget.setEnabled(was_enabled)
            except Exception as exc:
                if "wrapped C/C++ object" not in str(exc):
                    restore_failures.append(exc)
        if scanlist is not None:
            try:
                scanlist.set_ui_sealed(False)
            except Exception as exc:
                restore_failures.append(exc)
        if restore_failures:
            details = "; ".join(
                f"{type(error).__name__}: {error}" for error in restore_failures
            )
            raise RuntimeError(
                f"UI restoration failed: {details}"
            )

    def manager_operation_blockers(self):
        blockers = []
        scanlist = getattr(self, "scanlist", None)
        scan_blockers = getattr(scanlist, "catalog_mutation_blockers", None)
        if callable(scan_blockers):
            blockers.extend(scan_blockers())
        if self._catalog_mutation_in_progress:
            blockers.append("catalog replacement in progress")
        if self._session_shutdown_in_progress:
            if not self._submitting_manager_teardown:
                blockers.append("application shutdown in progress")
        if self._shutdown_retry_required:
            if not self._submitting_manager_teardown:
                blockers.append("application shutdown retry required")
        if self._session_shutdown_complete:
            blockers.append("application shutdown complete")
        return tuple(dict.fromkeys(str(blocker) for blocker in blockers))

    def reserve_runtime_activity(self, kind, description=None):
        manager = self.device_manager
        reserve = getattr(manager, "reserve_activity", None)
        if callable(reserve):
            return reserve(kind, description)
        return _NullActivityReservation()

    def device_request_session(self, expected_generation=None):
        manager = self.device_manager
        session_call = getattr(manager, "session_call", None)
        if callable(session_call):
            return session_call(expected_generation=expected_generation)
        return nullcontext(self._applied_device_snapshot)

    def _show_and_focus_window(self, window):
        if window is None:
            return

        window.show()
        if hasattr(window, "isMinimized") and window.isMinimized():
            window.showNormal()
        if hasattr(window, "raise_"):
            window.raise_()
        if hasattr(window, "activateWindow"):
            window.activateWindow()

    def open_scan_list_window_clicked(self):
        self._show_and_focus_window(self.scanlist)

    def open_setup_capture_dialog(self):
        dialog = SetupCaptureDialog(self.setup_capture, parent=self)
        dialog.exec()

    def _prepare_device_button_reconciliation(self, equipment):
        """Build a side-effect-minimal button plan before changing the layout."""

        existing_buttons = dict(getattr(self, "_equipment_buttons_by_label", {}))
        existing_windows = dict(getattr(self, "_equipment_button_windows", {}))
        planned_buttons = {}
        created_buttons = []
        old_window_titles = []

        try:
            for equipment_name, window in equipment.items():
                window_title = getattr(window, "windowTitle", None)
                old_window_titles.append(
                    (
                        window,
                        window_title() if callable(window_title) else None,
                    )
                )
                window.setWindowTitle(equipment_name)
                if (
                    equipment_name in existing_buttons
                    and existing_windows.get(equipment_name) is window
                ):
                    button = existing_buttons[equipment_name]
                else:
                    button = QtWidgets.QPushButton()
                    button.setText(equipment_name)
                    button.clicked.connect(
                        lambda _checked=False, target=window: (
                            self._show_and_focus_window(target)
                        )
                    )
                    created_buttons.append(button)
                planned_buttons[equipment_name] = button
        except Exception as prepare_error:
            rollback_failures = []
            for window, title in reversed(old_window_titles):
                if title is not None:
                    try:
                        window.setWindowTitle(title)
                    except Exception as rollback_error:
                        rollback_failures.append(
                            ("restore prepared device window title", rollback_error)
                        )
            for button in created_buttons:
                try:
                    button.deleteLater()
                except Exception as rollback_error:
                    rollback_failures.append(
                        ("dispose prepared device button", rollback_error)
                    )
            if rollback_failures:
                raise DeviceCatalogRollbackError(
                    prepare_error,
                    rollback_failures,
                ) from prepare_error
            raise

        return {
            "old_buttons": existing_buttons,
            "old_windows": existing_windows,
            "new_buttons": planned_buttons,
            "new_windows": dict(equipment),
            "created_buttons": tuple(created_buttons),
            "old_window_titles": tuple(old_window_titles),
        }

    def _commit_device_button_reconciliation(self, plan) -> None:
        """Apply one prepared layout replacement, restoring the old grid on error."""

        old_buttons = plan["old_buttons"]
        new_buttons = plan["new_buttons"]
        layout = self.devices_grid_layout

        try:
            for button in old_buttons.values():
                layout.removeWidget(button)
            for index, button in enumerate(new_buttons.values()):
                layout.addWidget(button, index // 6, index % 6)
        except Exception as commit_error:
            try:
                self._rollback_device_button_reconciliation(plan)
            except DeviceCatalogRollbackError as rollback_error:
                raise DeviceCatalogRollbackError(
                    commit_error,
                    rollback_error.failures,
                ) from commit_error
            raise

        retained_ids = {id(button) for button in new_buttons.values()}
        for button in old_buttons.values():
            if id(button) in retained_ids:
                continue
            button.hide()

        self._equipment_buttons_by_label = dict(new_buttons)
        self._equipment_button_windows = dict(plan["new_windows"])
        self.open_equipment_buttons = list(new_buttons.values())

    def _rollback_device_button_reconciliation(self, plan) -> None:
        layout = self.devices_grid_layout
        rollback_failures = []

        def attempt(operation, callback):
            try:
                callback()
            except Exception as rollback_error:
                rollback_failures.append((operation, rollback_error))

        for button in plan["new_buttons"].values():
            attempt("remove staged device button", lambda button=button: layout.removeWidget(button))
        for index, button in enumerate(plan["old_buttons"].values()):
            attempt("show previous device button", button.show)
            attempt(
                "restore previous device button",
                lambda index=index, button=button: layout.addWidget(
                    button,
                    index // 6,
                    index % 6,
                ),
            )
        for button in plan["created_buttons"]:
            try:
                button.clicked.disconnect()
            except (RuntimeError, TypeError):
                pass
            attempt("hide staged device button", button.hide)
            attempt(
                "detach staged device button",
                lambda button=button: button.setParent(None),
            )
            attempt("dispose staged device button", button.deleteLater)
        self._equipment_buttons_by_label = dict(plan["old_buttons"])
        self._equipment_button_windows = dict(plan["old_windows"])
        self.open_equipment_buttons = list(plan["old_buttons"].values())
        if rollback_failures:
            raise DeviceCatalogRollbackError(
                RuntimeError("device button reconciliation rollback failed"),
                rollback_failures,
            )

    @staticmethod
    def _finalize_device_button_reconciliation(plan) -> None:
        retained_ids = {id(button) for button in plan["new_buttons"].values()}
        for button in plan["old_buttons"].values():
            if id(button) in retained_ids:
                continue
            try:
                button.clicked.disconnect()
                button.setParent(None)
                button.deleteLater()
            except (RuntimeError, TypeError):
                pass

    @staticmethod
    def _restore_prepared_device_titles(plan) -> None:
        rollback_failures = []
        for window, title in reversed(plan["old_window_titles"]):
            if title is not None:
                try:
                    window.setWindowTitle(title)
                except Exception as rollback_error:
                    rollback_failures.append(
                        ("restore prepared device window title", rollback_error)
                    )
        if rollback_failures:
            raise DeviceCatalogRollbackError(
                RuntimeError("device title restoration failed"),
                rollback_failures,
            )

    # artificial channels

    def setup_artificial_channel_info(self):
        self.artificial_channel_logic = ArtificialChannelLogic(
            # Set Value of the 2D window. A write through the channel service
            # (scan, queue, router) reaches the original channels with its own
            # context instead.
            write_channel=lambda value, channel: self.write_info(
                value, channel, WriteSource.WINDOW
            ),
            read_channel=self.read_info,
            parent=self,
            original_channel_x_limits=(-1.0, 1.0),
            original_channel_y_limits=(-1.0, 1.0),
            should_abort_ramp=self.should_abort_artificial_ramp,
            resolve_device_label=self.resolve_device_label_for_channel,
        )
        self.update_artificial_channel_scan_info()
        self.channel_service.add_provider(
            artificial_provider(self.artificial_channel_logic.pair)
        )

        self.artificial_channel_2d = ArtificialChannel2D(
            logic=self.artificial_channel_logic,
            setter_equipment_info=self.setter_equipment_info,
            on_config_preflight=self.preflight_artificial_channel_config,
            on_config_applied=self.on_artificial_channel_config_applied,
            parent=None,
        )
        self.artificialChanne2D_button.clicked.connect(
            self.open_artificial_channel_2d_window
        )

    def open_artificial_channel_2d_window(self):
        self._show_and_focus_window(self.artificial_channel_2d)

    def update_artificial_channel_scan_info(self):
        self.equations = dict(self.artificial_channel_logic.equations)
        self.setter_equipment_info_for_scanning["artificial_channel"] = {
            channel: self._make_artificial_channel_writer(channel)
            for channel in self.artificial_channel_logic.artificial_channels
        }
        self.getter_equipment_info_for_scanning["artificial_channel"] = {
            channel: self._make_artificial_channel_reader(channel)
            for channel in self.artificial_channel_logic.artificial_channels
        }
        self.setter_equipment_info["artificial_channel"] = list(
            self.artificial_channel_logic.artificial_channels
        )
        self.getter_equipment_info["artificial_channel"] = list(
            self.artificial_channel_logic.artificial_channels
        )

    def _default_setter_callables(self):
        """Built-in ``default_*`` setters (the system device): timing helpers
        and the Slack ping."""
        return self.system_device.setters()

    def _guarded_device_call(self, device, call):
        """Run a Runner call of ``device`` under the device manager's call
        guard (admission, catalog generation, in-flight accounting), as the
        manager-bound catalog callables do."""
        generations = self._device_record_generations(self._applied_device_snapshot)
        return self._bind_manager_device_call(device, generations.get(device), call)()

    def _declarative_runners(self):
        """``{label: Runner}`` of the declarative devices (their logic is the
        bridge facade); the channel service submits to these Runners."""
        return {
            label: equipment.logic.runner
            for label, equipment in self.equips.items()
            if isinstance(getattr(equipment, "logic", None), LogicFacade)
        }

    def setup_default_channel_info(self):
        setters = self._default_setter_callables()
        self.setter_equipment_info_for_scanning["default"] = setters
        self.getter_equipment_info_for_scanning["default"] = {}
        self.setter_equipment_info["default"] = list(setters)
        self.getter_equipment_info["default"] = []

    def _default_scan_range_limits_path(self) -> str:
        root_dir = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
        return os.path.join(root_dir, self.SCAN_RANGE_CONFIG_FILENAME)

    def open_scan_range_window_clicked(self):
        self._show_and_focus_window(self.scan_range_window)

    def should_abort_artificial_ramp(self) -> bool:
        return bool(getattr(self, "_force_stop_requested", False))

    def resolve_device_label_for_channel(self, channel_name: str) -> str:
        for label in self.setter_equipment_info_for_scanning.keys():
            if channel_name.startswith(f"{label}_"):
                return label
        for label in self.getter_equipment_info_for_scanning.keys():
            if channel_name.startswith(f"{label}_"):
                return label
        if "_" in channel_name:
            return channel_name.rsplit("_", 1)[0]
        return channel_name

    def _set_scan_range_status(self, message):
        if hasattr(self, "scan_range_window"):
            self.scan_range_window.set_status(message)

    def _log_scan_range(self, level, message):
        self.sig_scan_range_log.emit(str(level), str(message))

    @QtCore.pyqtSlot(str, str)
    def _append_scan_range_log(self, level, message):
        if hasattr(self, "scan_range_window"):
            self.scan_range_window.append_log(level, message)

    def _session_device_channels(self, name):
        if self.device_channels is None:
            raise RuntimeError("no channel information for this start")
        return self.device_channels(name)

    def _scan_range_change_blockers(self):
        """Why scan ranges cannot change now: a scan or the queue runs."""
        scanlist = getattr(self, "scanlist", None)
        blockers_getter = getattr(scanlist, "catalog_mutation_blockers", None)
        if not callable(blockers_getter):
            return ()
        return tuple(str(blocker) for blocker in blockers_getter())

    def apply_session_scan_ranges(self, name, scan_ranges):
        """Store one device's scan ranges (Scan Range window of a Device
        Manager start), save the working file and reload the limits scans
        use. Returns an error text, or "" when stored. Refused while a scan
        or the queue runs; a failed save restores the previous ranges."""
        session = self.device_session
        blockers = self._scan_range_change_blockers()
        if blockers:
            return f"a scan or the queue is running ({', '.join(blockers)})"
        previous = session.device(name).entry
        try:
            session.set_scan_settings(
                name, scan_ranges=scan_ranges, scan_channels=previous.scan_channels
            )
        except Exception as exc:  # SessionError: shown, nothing changed
            return str(exc)
        try:
            session.save(self.device_config_path)
        except Exception as exc:
            session.set_scan_settings(
                name,
                scan_ranges=previous.scan_ranges,
                scan_channels=previous.scan_channels,
            )
            message = f"[ScanRange] Could not save {self.device_config_path}: {exc}. The previous scan ranges of {name} stay."
            self._log_scan_range("ERROR", message)
            self.log_system_message("ERROR", message)
            return f"could not save {self.device_config_path}: {exc}"
        self._log_scan_range("INFO", f"[ScanRange] {name}: scan ranges changed and saved.")
        self.reload_scan_range_limits()
        return ""

    def _reload_session_scan_limits(self):
        """Limits of a Device Manager start: each control channel's scan
        range, an empty side taken from the driver's maximum range."""
        limits = {}
        problems = []
        for device in self.device_session.devices():
            if device.entry.problem or device.status is DeviceStatus.BUILD_FAILED:
                continue
            try:
                channels = self._session_device_channels(device.name)
            except Exception as exc:
                problems.append(f"{device.name}: {exc}")
                continue
            if channels.problem:
                if device.entry.scan_ranges:
                    problems.append(f"{device.name}: {channels.problem}")
                continue
            limits.update(scan_limits(device.entry, channels))
        for problem in problems:
            message = f"[ScanRange] Scan ranges not applied for {problem}"
            self._log_scan_range("WARNING", message)
            self.log_system_message("WARNING", message)
        self.scan_range_limits = limits
        self._refresh_active_scan_range_limits()
        message = (
            f"[ScanRange] {len(limits)} channel limit(s) from the device config "
            f"and the drivers' maximum ranges; {len(self.active_scan_range_limits)} "
            "active for the current device catalog."
        )
        self._set_scan_range_status(message)
        self._log_scan_range("INFO", message)
        self.log_system_message("INFO", message)
        return True

    def reload_scan_range_limits(self):
        if self.device_session is not None:
            return self._reload_session_scan_limits()
        file_path = self.scan_range_limits_path

        try:
            with open(file_path, "r", encoding="utf-8") as handle:
                payload = json.load(handle)
        except FileNotFoundError:
            message = (
                f"[ScanRange] Config file not found at '{file_path}'. "
                "Keeping previous limits."
            )
            self._set_scan_range_status(message)
            self._log_scan_range("ERROR", message)
            self.log_system_message("ERROR", message)
            return False
        except (json.JSONDecodeError, OSError) as exc:
            message = (
                f"[ScanRange] Failed to read '{file_path}': {exc}. "
                "Keeping previous limits."
            )
            self._set_scan_range_status(message)
            self._log_scan_range("ERROR", message)
            self.log_system_message("ERROR", message)
            return False

        try:
            parsed_limits, warnings = parse_scan_range_entries(payload)
        except Exception as exc:
            message = (
                f"[ScanRange] Invalid config format in '{file_path}': {exc}. "
                "Keeping previous limits."
            )
            self._set_scan_range_status(message)
            self._log_scan_range("ERROR", message)
            self.log_system_message("ERROR", message)
            return False

        for warning in warnings:
            self._log_scan_range("WARNING", warning)
        if warnings:
            self.log_system_message(
                "WARNING",
                f"[ScanRange] Ignored {len(warnings)} invalid configuration "
                "entry or entries; see the Scan Range log for details.",
            )

        self.scan_range_limits = parsed_limits
        self._refresh_active_scan_range_limits()
        message = (
            f"[ScanRange] Loaded {len(parsed_limits)} valid limit entries from "
            f"'{file_path}'; {len(self.active_scan_range_limits)} active for the "
            f"current device catalog; {len(warnings)} warning(s)."
        )
        self._set_scan_range_status(message)
        self._log_scan_range("INFO", message)
        self.log_system_message("INFO", message)
        return True

    def on_artificial_channel_config_applied(self):
        self.apply_device_snapshot(self._applied_device_snapshot)
        self.equations = dict(self.artificial_channel_logic.equations)

    def preflight_artificial_channel_config(
        self,
        *,
        original_channel_x_name,
        original_channel_y_name,
        artificial_channel_x_name,
        artificial_channel_y_name,
    ):
        del original_channel_x_name, original_channel_y_name
        if (
            self._session_shutdown_in_progress
            or self._shutdown_retry_required
            or self._session_shutdown_complete
        ):
            raise DeviceCatalogBusyError(("application shutdown in progress",))
        if self._catalog_mutation_in_progress:
            raise DeviceCatalogBusyError(("catalog replacement in progress",))
        if (
            self._manager_operation is not None
            or bool(getattr(self.device_manager, "operation_in_progress", False))
        ):
            raise DeviceCatalogBusyError(("device teardown in progress",))
        self._ensure_catalog_mutation_idle()
        staged_snapshot = self._build_catalog_snapshot(
            self._applied_device_snapshot,
            artificial_channels=(
                artificial_channel_x_name,
                artificial_channel_y_name,
            ),
        )
        self._preflight_catalog_references(staged_snapshot)

    def write_artificial_channel(self, val, variable):
        self.artificial_channel_logic.set_channel_value(variable, val)

    def read_artificial_channel(self, variable):
        return self.artificial_channel_logic.read_channel_value(variable)

    def _make_artificial_channel_writer(self, channel_name):
        return lambda val, channel_name=channel_name: self.write_artificial_channel(
            val, channel_name
        )

    def _make_artificial_channel_reader(self, channel_name):
        return lambda channel_name=channel_name: self.read_artificial_channel(
            channel_name
        )

    # shift compensation

    def setup_shift_compensation_info(self):
        self.shift_compensation_logic = ShiftCompensationLogic(
            value_record=self.channel_value_record
        )
        # log_system_message may be called from any thread.
        self.shift_compensation_logic.events.subscribe(
            lambda entry: self.log_system_message(entry.level, entry.message), LogEntry
        )
        for provider in compensation_providers(self.shift_compensation_logic):
            self.channel_service.add_provider(provider)
        self.update_shift_compensation_scan_info()
        # The window is built on first open; it needs pyqtgraph and the
        # channel lists, and nothing else depends on it.
        self.shift_compensation_window = None

    def _shift_compensation_window_or_create(self):
        window = getattr(self, "shift_compensation_window", None)
        if window is None:
            from .shift_compensation.window import ShiftCompensationWindow

            window = ShiftCompensationWindow(
                logic=self.shift_compensation_logic,
                apply_change=self.apply_shift_compensation_change,
                value_record=self.channel_value_record,
                parent=None,
                busy_reason=self._shift_compensation_busy_reason,
                default_folder=self._serial_folder,
            )
            self.shift_compensation_window = window
            self._refresh_shift_compensation_window(self._catalog_snapshot)
        return window

    def open_shift_compensation_window(self):
        self._show_and_focus_window(self._shift_compensation_window_or_create())

    @staticmethod
    def _shift_compensation_raw_channels(channel_maps):
        """Full channel names that may be a mapping's source or target."""

        return {
            f"{label}_{channel}"
            for label, channels in channel_maps.items()
            if label not in SHIFT_COMPENSATION_GROUPS and label != "default"
            for channel in channels
        }

    def _shift_compensation_callables(self, raw_setters, raw_getters):
        """Catalog entries of the compensated groups. The channel service
        reaches the channels through their virtual provider."""

        sources, targets = self.shift_compensation_logic.published_channels(
            raw_setters, raw_getters
        )
        setters = {}
        getters = {}
        for group, channels in (
            (SHIFT_COMPENSATION_SOURCE_GROUP, sources),
            (SHIFT_COMPENSATION_TARGET_GROUP, targets),
        ):
            if channels:
                setters[group] = {
                    channel: (lambda val, full=f"{group}_{channel}": self.write_info(val, full))
                    for channel in channels
                }
                getters[group] = {
                    channel: (lambda full=f"{group}_{channel}": self.read_info(full))
                    for channel in channels
                }
        return setters, getters

    def update_shift_compensation_scan_info(self):
        """Add the compensated groups to the start-up catalog maps."""

        for group in SHIFT_COMPENSATION_GROUPS:
            for maps in (
                self.setter_equipment_info_for_scanning,
                self.getter_equipment_info_for_scanning,
                self.setter_equipment_info,
                self.getter_equipment_info,
            ):
                maps.pop(group, None)
        raw_setters = self._shift_compensation_raw_channels(
            self.setter_equipment_info
        )
        raw_getters = self._shift_compensation_raw_channels(
            self.getter_equipment_info
        )
        self.shift_compensation_logic.set_available_channels(raw_setters, raw_getters)
        setters, getters = self._shift_compensation_callables(raw_setters, raw_getters)
        for group, channel_map in setters.items():
            self.setter_equipment_info_for_scanning[group] = channel_map
            self.setter_equipment_info[group] = list(channel_map)
        for group, channel_map in getters.items():
            self.getter_equipment_info_for_scanning[group] = channel_map
            self.getter_equipment_info[group] = list(channel_map)

    def _sync_shift_compensation_catalog(self, snapshot):
        """After a catalog install: drop broken mappings, refresh the window."""

        logic = getattr(self, "shift_compensation_logic", None)
        if logic is None:
            return
        logic.set_available_channels(
            self._shift_compensation_raw_channels(snapshot.setter_channels),
            self._shift_compensation_raw_channels(snapshot.getter_channels),
        )
        self._refresh_shift_compensation_window(snapshot)

    def _refresh_shift_compensation_window(self, snapshot):
        window = getattr(self, "shift_compensation_window", None)
        if window is None or snapshot is None:
            return
        raw = lambda maps: {
            label: list(channels)
            for label, channels in maps.items()
            if label not in SHIFT_COMPENSATION_GROUPS and label != "default"
        }
        window.refresh_channel_choices(
            raw(snapshot.setter_channels),
            raw(snapshot.getter_channels),
        )

    def _ensure_shift_compensation_change_allowed(self):
        if (
            self._session_shutdown_in_progress
            or self._shutdown_retry_required
            or self._session_shutdown_complete
        ):
            raise DeviceCatalogBusyError(("application shutdown in progress",))
        if self._catalog_mutation_in_progress:
            raise DeviceCatalogBusyError(("catalog replacement in progress",))
        if (
            self._manager_operation is not None
            or bool(getattr(self.device_manager, "operation_in_progress", False))
        ):
            raise DeviceCatalogBusyError(("device teardown in progress",))
        self._ensure_catalog_mutation_idle()

    def _shift_compensation_busy_reason(self) -> str:
        """Why mapping edits are locked now ("" when they are allowed)."""

        try:
            self._ensure_shift_compensation_change_allowed()
        except DeviceCatalogBusyError as exc:
            return ", ".join(exc.blockers) or "busy"
        return ""

    def apply_shift_compensation_change(self, mutate):
        """Run ``mutate()`` on the mapping state and republish the catalog.

        Refused (state restored, exception raised) while a scan or another
        catalog change is running, or when a queued scan still uses a
        compensated channel that the change would remove.
        """

        logic = self.shift_compensation_logic
        self._ensure_shift_compensation_change_allowed()
        previous = logic.capture_state()
        try:
            result = mutate()
            staged_snapshot = self._build_catalog_snapshot(
                self._applied_device_snapshot
            )
            self._preflight_catalog_references(staged_snapshot)
            self.apply_device_snapshot(self._applied_device_snapshot)
        except Exception:
            logic.restore_state(previous)
            raise
        return result

    ## Adding devices and make equipment info

    @property
    def current_catalog_snapshot(self) -> DeviceCatalogSnapshot:
        return self._catalog_snapshot

    @property
    def catalog_snapshot(self) -> DeviceCatalogSnapshot:
        return self._catalog_snapshot

    def _build_catalog_snapshot(
        self,
        device_snapshot,
        *,
        artificial_channels=None,
    ) -> DeviceCatalogSnapshot:
        equipment = dict(device_snapshot.equipment)
        setter_filters = dict(device_snapshot.setter_filters)
        getter_filters = dict(device_snapshot.getter_filters)
        setter_callables = {}
        getter_callables = {}
        record_generations = self._device_record_generations(device_snapshot)

        for equipment_label, equipment_window in equipment.items():
            setters, getters = self._discover_variables_dictionary(
                equipment_window,
                equipment_label,
                setter_filters.get(equipment_label),
                getter_filters.get(equipment_label),
                device_generation=record_generations.get(equipment_label),
            )
            setter_callables[equipment_label] = setters
            getter_callables[equipment_label] = getters

        setter_callables["default"] = self._default_setter_callables()
        getter_callables["default"] = {}

        if hasattr(self, "artificial_channel_logic"):
            if artificial_channels is None:
                artificial_channels = self.artificial_channel_logic.artificial_channels
            setter_callables["artificial_channel"] = {
                channel: self._make_artificial_channel_writer(channel)
                for channel in artificial_channels
            }
            getter_callables["artificial_channel"] = {
                channel: self._make_artificial_channel_reader(channel)
                for channel in artificial_channels
            }

        if hasattr(self, "shift_compensation_logic"):
            compensated_setters, compensated_getters = (
                self._shift_compensation_callables(
                    self._shift_compensation_raw_channels(setter_callables),
                    self._shift_compensation_raw_channels(getter_callables),
                )
            )
            setter_callables.update(compensated_setters)
            getter_callables.update(compensated_getters)

        setter_channels = {
            label: tuple(channels)
            for label, channels in (
                (label, channel_map.keys())
                for label, channel_map in setter_callables.items()
            )
        }
        getter_channels = {
            label: tuple(channels)
            for label, channels in (
                (label, channel_map.keys())
                for label, channel_map in getter_callables.items()
            )
        }
        router_catalog = self.build_device_channel_catalog(
            setter_channels,
            getter_channels,
            equipment=equipment,
        )
        active_scan_range_limits = self._build_active_scan_range_limits(
            setter_channels
        )
        return DeviceCatalogSnapshot(
            profile_name=device_snapshot.profile_name,
            equipment=equipment,
            setter_filters=setter_filters,
            getter_filters=getter_filters,
            setter_callables=setter_callables,
            getter_callables=getter_callables,
            setter_channels=setter_channels,
            getter_channels=getter_channels,
            router_catalog=router_catalog,
            active_scan_range_limits=active_scan_range_limits,
        )

    @staticmethod
    def _device_record_generations(device_snapshot):
        return {
            str(record.device_id): int(getattr(record, "generation", 0))
            for record in getattr(device_snapshot, "records", ())
        }

    def _bind_manager_device_call(
        self,
        equipment_label,
        device_generation,
        callback,
    ):
        manager = self.device_manager
        bind_call = getattr(manager, "bind_call", None)
        if device_generation is None or not callable(bind_call):
            return callback
        return bind_call(equipment_label, device_generation, callback)

    def _capture_current_catalog_snapshot(self, profile_name):
        return DeviceCatalogSnapshot(
            profile_name=profile_name,
            equipment=self.equips,
            setter_filters=self.equips_set_channels,
            getter_filters=self.equips_get_channels,
            setter_callables=self.setter_equipment_info_for_scanning,
            getter_callables=self.getter_equipment_info_for_scanning,
            setter_channels=self.setter_equipment_info,
            getter_channels=self.getter_equipment_info,
            router_catalog=self.build_device_channel_catalog(equipment=self.equips),
            active_scan_range_limits=self._build_active_scan_range_limits(
                self.setter_equipment_info
            ),
        )

    @staticmethod
    def _mutable_router_catalog(snapshot):
        return {
            label: {
                "readable": list(channel_info["readable"]),
                "writable": list(channel_info["writable"]),
            }
            for label, channel_info in snapshot.router_catalog.items()
        }

    @staticmethod
    def _mutable_callable_maps(values):
        return {
            label: dict(channel_map)
            for label, channel_map in values.items()
        }

    @staticmethod
    def _mutable_channel_maps(values):
        return {
            label: list(channel_names)
            for label, channel_names in values.items()
        }

    def _install_catalog_snapshot(self, snapshot) -> None:
        self.equips = dict(snapshot.equipment)
        self.equips_set_channels = dict(snapshot.setter_filters)
        self.equips_get_channels = dict(snapshot.getter_filters)
        self.setter_equipment_info_for_scanning = self._mutable_callable_maps(
            snapshot.setter_callables
        )
        self.getter_equipment_info_for_scanning = self._mutable_callable_maps(
            snapshot.getter_callables
        )
        self.setter_equipment_info = self._mutable_channel_maps(
            snapshot.setter_channels
        )
        self.getter_equipment_info = self._mutable_channel_maps(
            snapshot.getter_channels
        )
        self.device_channel_catalog = self._mutable_router_catalog(snapshot)
        self.active_scan_range_limits = dict(snapshot.active_scan_range_limits)
        self._catalog_snapshot = snapshot
        self._sync_shift_compensation_catalog(snapshot)

    @staticmethod
    def _full_channels(channel_maps):
        return {
            f"{device_label}_{channel_name}"
            for device_label, channel_names in channel_maps.items()
            for channel_name in channel_names
        }

    def _build_active_scan_range_limits(self, setter_channels):
        writable = {
            (device_label, channel_name)
            for device_label, channel_names in setter_channels.items()
            for channel_name in channel_names
        }
        return {
            key: bounds
            for key, bounds in self.scan_range_limits.items()
            if key in writable
        }

    def _refresh_active_scan_range_limits(self) -> None:
        snapshot = getattr(self, "_catalog_snapshot", None)
        if snapshot is None:
            self.active_scan_range_limits = {}
            return
        active_limits = self._build_active_scan_range_limits(
            snapshot.setter_channels
        )
        snapshot = replace(
            snapshot,
            active_scan_range_limits=active_limits,
        )
        self._catalog_snapshot = snapshot
        self.active_scan_range_limits = dict(snapshot.active_scan_range_limits)

    @staticmethod
    def _normalize_reference_descriptions(references):
        if references is None:
            return ()
        if isinstance(references, str):
            return (references,)
        if isinstance(references, dict):
            references = references.values()
        try:
            return tuple(str(reference) for reference in references)
        except TypeError:
            return (str(references),)

    def _scanlist_channel_references(self, removed_setters, removed_getters):
        scanlist = getattr(self, "scanlist", None)
        finder = getattr(scanlist, "find_channel_references", None)
        if not callable(finder):
            return ()
        references = finder(
            removed_setters=removed_setters,
            removed_getters=removed_getters,
            blocking_only=True,
        )
        return self._normalize_reference_descriptions(references)

    def _artificial_channel_references(self, removed_setters):
        artificial_window = getattr(self, "artificial_channel_2d", None)
        logic = getattr(self, "artificial_channel_logic", None)
        if artificial_window is None or logic is None:
            return ()

        candidates = (
            ("artificial-channel active x", logic.original_channel_x_name),
            ("artificial-channel active y", logic.original_channel_y_name),
            (
                "artificial-channel draft x",
                artificial_window.ocx_nested_menu.name
                or artificial_window.ocx_nested_menu.unresolved_name,
            ),
            (
                "artificial-channel draft y",
                artificial_window.ocy_nested_menu.name
                or artificial_window.ocy_nested_menu.unresolved_name,
            ),
        )
        return tuple(
            f"{source}: {channel_name}"
            for source, channel_name in candidates
            if channel_name in removed_setters
        )

    def _device_owned_catalog_references(
        self,
        removed_setters,
        removed_getters,
        removed_device_labels,
    ):
        references = []
        for equipment in self.equips.values():
            finder = getattr(equipment, "find_catalog_references", None)
            if not callable(finder):
                continue
            references.extend(
                self._normalize_reference_descriptions(
                    finder(
                        removed_setters=removed_setters,
                        removed_getters=removed_getters,
                        removed_device_labels=removed_device_labels,
                    )
                )
            )
        return tuple(references)

    def find_channel_references(
        self,
        removed_setters,
        removed_getters=(),
        removed_device_labels=(),
    ):
        removed_setters = set(removed_setters)
        removed_getters = set(removed_getters)
        removed_device_labels = set(removed_device_labels)
        references = (
            *self._scanlist_channel_references(removed_setters, removed_getters),
            *self._artificial_channel_references(removed_setters),
            *self._device_owned_catalog_references(
                removed_setters,
                removed_getters,
                removed_device_labels,
            ),
        )
        return tuple(dict.fromkeys(references))

    def _reference_device_label(self, channel_name):
        candidates = [
            label
            for label in self._catalog_snapshot.equipment
            if channel_name.startswith(f"{label}_")
        ]
        if not candidates:
            return None
        return max(candidates, key=len)

    def find_device_references(self, label):
        snapshot = self._catalog_snapshot
        removed_setters = {
            f"{label}_{channel_name}"
            for channel_name in snapshot.setter_channels.get(label, ())
        }
        removed_getters = {
            f"{label}_{channel_name}"
            for channel_name in snapshot.getter_channels.get(label, ())
        }
        references = list(
            self.find_channel_references(
                removed_setters,
                removed_getters,
                removed_device_labels={label},
            )
        )

        scanlist = getattr(self, "scanlist", None)
        scan_finder = getattr(scanlist, "find_device_references", None)
        if callable(scan_finder):
            references.extend(
                self._normalize_reference_descriptions(
                    scan_finder(label, blocking_only=True)
                )
            )
        reference_uses = getattr(scanlist, "reference_uses", None)
        if callable(reference_uses):
            for reference in reference_uses():
                if reference.collection in {"past", "available-template"}:
                    continue
                if self._reference_device_label(str(reference.channel)) == label:
                    references.append(str(reference))

        artificial_window = getattr(self, "artificial_channel_2d", None)
        logic = getattr(self, "artificial_channel_logic", None)
        if artificial_window is not None and logic is not None:
            candidates = (
                ("artificial-channel active x", logic.original_channel_x_name),
                ("artificial-channel active y", logic.original_channel_y_name),
                (
                    "artificial-channel draft x",
                    artificial_window.ocx_nested_menu.name
                    or artificial_window.ocx_nested_menu.unresolved_name,
                ),
                (
                    "artificial-channel draft y",
                    artificial_window.ocy_nested_menu.name
                    or artificial_window.ocy_nested_menu.unresolved_name,
                ),
            )
            references.extend(
                f"{source}: {channel_name}"
                for source, channel_name in candidates
                if self._reference_device_label(channel_name) == label
            )
        return tuple(dict.fromkeys(references))

    def _preflight_catalog_references(self, new_snapshot):
        old_snapshot = getattr(self, "_catalog_snapshot", None)
        if old_snapshot is None:
            return
        removed_setters = self._full_channels(old_snapshot.setter_channels) - (
            self._full_channels(new_snapshot.setter_channels)
        )
        removed_getters = self._full_channels(old_snapshot.getter_channels) - (
            self._full_channels(new_snapshot.getter_channels)
        )
        removed_labels = set(old_snapshot.equipment) - set(new_snapshot.equipment)
        if not removed_setters and not removed_getters and not removed_labels:
            return
        references = list(
            self.find_channel_references(
                removed_setters,
                removed_getters,
                removed_device_labels=removed_labels,
            )
        )
        for label in sorted(removed_labels):
            references.extend(self.find_device_references(label))
        references = tuple(dict.fromkeys(references))
        if references:
            raise DeviceCatalogReferenceError(
                removed_setters,
                removed_getters,
                references,
                removed_labels,
            )

    @staticmethod
    def _router_metadata_objects(equipment):
        objects = []
        seen = set()

        def append_object(obj):
            if obj is None or id(obj) in seen:
                return
            seen.add(id(obj))
            objects.append(obj)
            children_getter = getattr(obj, "command_router_children", None)
            if callable(children_getter):
                children = tuple(children_getter())
            else:
                children = (
                    getattr(obj, "logic", None),
                    getattr(obj, "hardware", None),
                )
            for child in children:
                append_object(child)

        for equipment_window in equipment:
            append_object(equipment_window)
        return tuple(objects)

    def _capture_router_metadata_for_replacements(self, equipment):
        old_equipment = getattr(self, "equips", {})
        new_labels_by_identity = {}
        for device_label, equipment_window in equipment.items():
            new_labels_by_identity.setdefault(id(equipment_window), []).append(device_label)
        for old_label, equipment_window in old_equipment.items():
            new_labels = new_labels_by_identity.get(id(equipment_window), ())
            if new_labels and old_label not in new_labels:
                raise DeviceCatalogError(
                    "device labels are stable; applying one existing instance under "
                    f"a new label is unsupported ({old_label!r} -> {new_labels[0]!r})"
                )
        if any(len(labels) > 1 for labels in new_labels_by_identity.values()):
            raise DeviceCatalogError(
                "one device instance cannot be published under multiple labels"
            )

        replacements = {
            device_label: equipment_window
            for device_label, equipment_window in equipment.items()
            if old_equipment.get(device_label) is not equipment_window
        }
        removed = {
            device_label: equipment_window
            for device_label, equipment_window in old_equipment.items()
            if equipment.get(device_label) is not equipment_window
        }
        replacement_objects = self._router_metadata_objects(replacements.values())
        retained_object_ids = {
            id(obj) for obj in self._router_metadata_objects(equipment.values())
        }
        removed_objects = tuple(
            obj
            for obj in self._router_metadata_objects(removed.values())
            if id(obj) not in retained_object_ids
        )
        affected_objects = (*replacement_objects, *removed_objects)
        for obj in affected_objects:
            configure_router = getattr(obj, "configure_command_router", None)
            detach_router = getattr(obj, "detach_command_router", None)
            if callable(configure_router) and not callable(detach_router):
                raise DeviceCatalogError(
                    "runtime catalog replacement requires objects with "
                    "configure_command_router() to also implement an idempotent "
                    "detach_command_router() rollback hook"
                )
        missing = object()
        captured = []
        for obj in affected_objects:
            captured.append(
                (
                    obj,
                    {
                        attribute: getattr(obj, attribute, missing)
                        for attribute in (
                            "command_router",
                            "device_label",
                            "source_device",
                        )
                    },
                )
            )
        return {
            "replacements": replacements,
            "removed": removed,
            "replacement_objects": replacement_objects,
            "removed_objects": removed_objects,
            "missing": missing,
            "captured": tuple(captured),
        }

    @staticmethod
    def _restore_router_metadata(capture) -> None:
        missing = capture["missing"]
        for obj, attributes in reversed(capture["captured"]):
            for attribute, value in attributes.items():
                try:
                    if value is missing:
                        delattr(obj, attribute)
                    else:
                        setattr(obj, attribute, value)
                except (AttributeError, RuntimeError):
                    pass

    def _inject_router_metadata_for_replacements(self, equipment, capture):
        visited_objects = set()
        for device_label, equipment_window in capture["replacements"].items():
            self._inject_command_router_into_object(
                equipment_window,
                device_label=device_label,
                visited_objects=visited_objects,
            )

    def _detach_router_metadata_from_objects(self, objects):
        for obj in reversed(tuple(objects)):
            detach_router = getattr(obj, "detach_command_router", None)
            if callable(detach_router):
                detach_router()
            for attribute in ("command_router", "device_label", "source_device"):
                try:
                    delattr(obj, attribute)
                except (AttributeError, RuntimeError):
                    pass

    def _restore_removed_router_attachments(self, capture):
        visited_objects = set()
        for device_label, equipment_window in capture["removed"].items():
            self._inject_command_router_into_object(
                equipment_window,
                device_label=device_label,
                visited_objects=visited_objects,
            )

    def _refresh_scanlist_catalog(self, snapshot):
        scanlist = getattr(self, "scanlist", None)
        if scanlist is None:
            return
        setter_info = self._mutable_channel_maps(snapshot.setter_channels)
        getter_info = self._mutable_channel_maps(snapshot.getter_channels)
        refresh_catalog = getattr(scanlist, "refresh_catalog", None)
        if callable(refresh_catalog):
            refresh_catalog(setter_info, getter_info)
            return
        scanlist.setter_equipment_info_updated(setter_info)
        scanlist.getter_equipment_info_updated(getter_info)

    def _restore_artificial_channel_choices(self, snapshot, selections):
        artificial_window = getattr(self, "artificial_channel_2d", None)
        if artificial_window is None:
            return
        artificial_window.refresh_channel_choices(
            self._mutable_channel_maps(snapshot.setter_channels)
        )
        artificial_window.ocx_nested_menu.set_chosen_one(selections[0])
        artificial_window.ocy_nested_menu.set_chosen_one(selections[1])

    def _ensure_catalog_mutation_idle(self) -> None:
        scanlist = getattr(self, "scanlist", None)
        blockers_getter = getattr(scanlist, "catalog_mutation_blockers", None)
        if not callable(blockers_getter):
            return
        blockers = tuple(blockers_getter())
        if blockers:
            raise DeviceCatalogBusyError(blockers)

    def _assert_catalog_ui_thread(self):
        if QtCore.QThread.currentThread() is not self.thread():
            raise RuntimeError(
                "device catalog snapshots must be prepared and applied on the UI thread"
            )

    @staticmethod
    def _device_records_match(first_records, second_records):
        """True when both record lists describe the same devices.

        A device's connection state and last error are left out: they change
        whenever a device connects or disconnects (also a connection that
        was still in progress at Enter ZMeter and finished later), and the
        channel catalog does not depend on them.
        """

        def catalog_fields(record):
            return (
                str(record.device_id),
                str(record.driver_id),
                int(getattr(record, "generation", 0)),
                bool(record.connect_on_start),
                record.setter_filter,
                record.getter_filter,
            )

        first_records = tuple(first_records)
        second_records = tuple(second_records)
        if len(first_records) != len(second_records):
            return False
        return all(
            catalog_fields(first) == catalog_fields(second)
            and first.instance is second.instance
            for first, second in zip(first_records, second_records)
        )

    @staticmethod
    def _device_snapshot_catalog_matches(first, second):
        if tuple(first.equipment) != tuple(second.equipment):
            return False
        if any(
            first.equipment[label] is not second.equipment[label]
            for label in first.equipment
        ):
            return False
        first_records = tuple(
            (
                str(record.device_id),
                int(getattr(record, "generation", 0)),
                record.instance,
            )
            for record in getattr(first, "records", ())
        )
        second_records = tuple(
            (
                str(record.device_id),
                int(getattr(record, "generation", 0)),
                record.instance,
            )
            for record in getattr(second, "records", ())
        )
        if len(first_records) != len(second_records):
            return False
        if any(
            first_id != second_id
            or first_generation != second_generation
            or first_instance is not second_instance
            for (
                first_id,
                first_generation,
                first_instance,
            ), (
                second_id,
                second_generation,
                second_instance,
            ) in zip(first_records, second_records)
        ):
            return False
        return (
            dict(first.setter_filters) == dict(second.setter_filters)
            and dict(first.getter_filters) == dict(second.getter_filters)
        )

    def _prepare_device_catalog_update(
        self,
        device_snapshot,
        *,
        operation,
        device_id,
        base_generation,
        proposed_generation,
    ):
        self._assert_catalog_ui_thread()
        current_generation = int(
            getattr(self._applied_device_snapshot, "generation", 0)
        )
        if current_generation != int(base_generation):
            raise DeviceCatalogError(
                "stale catalog proposal: MainWindow is at generation "
                f"{current_generation}, proposal expected {base_generation}"
            )
        snapshot_generation = int(getattr(device_snapshot, "generation", 0))
        if snapshot_generation != int(proposed_generation):
            raise DeviceCatalogError(
                "catalog proposal generation mismatch: snapshot is generation "
                f"{snapshot_generation}, proposal declared {proposed_generation}"
            )

        self._ensure_catalog_mutation_idle()
        staged_snapshot = self._build_catalog_snapshot(device_snapshot)
        self._preflight_catalog_references(staged_snapshot)
        # Validate the reversible router contract without attaching metadata or
        # changing any object, title, layout, menu, or published mapping.
        self._capture_router_metadata_for_replacements(staged_snapshot.equipment)
        for label, window in staged_snapshot.equipment.items():
            if not callable(getattr(window, "setWindowTitle", None)):
                raise DeviceCatalogError(
                    f"device '{label}' does not expose the required QWidget title API"
                )

        return _PreparedDeviceCatalogUpdate(
            operation=str(operation),
            device_id=str(device_id),
            base_generation=int(base_generation),
            proposed_generation=int(proposed_generation),
            base_catalog_snapshot=self._catalog_snapshot,
            proposed_device_snapshot=device_snapshot,
            staged_catalog_snapshot=staged_snapshot,
        )

    def apply_device_snapshot(
        self,
        device_snapshot,
    ) -> DeviceCatalogSnapshot:
        """Atomically rebuild and publish every catalog consumer from one input."""

        if (
            self._session_shutdown_in_progress
            or self._shutdown_retry_required
            or self._session_shutdown_complete
        ):
            raise DeviceCatalogBusyError(("application shutdown in progress",))
        if self.device_manager is not None:
            authoritative = self.device_manager.snapshot()
            record_labels = tuple(
                str(record.device_id)
                for record in getattr(device_snapshot, "records", ())
            )
            if (
                int(getattr(device_snapshot, "generation", 0))
                != int(getattr(authoritative, "generation", 0))
                or record_labels != tuple(device_snapshot.equipment)
                or not self._device_records_match(
                    getattr(device_snapshot, "records", ()),
                    getattr(authoritative, "records", ()),
                )
                or not self._device_snapshot_catalog_matches(
                    device_snapshot,
                    authoritative,
                )
            ):
                raise DeviceCatalogError(
                    "manager-backed MainWindow accepts only its manager's exact "
                    "authoritative snapshot"
                )

        return self._apply_device_snapshot_for_testing_or_legacy(device_snapshot)

    def _apply_device_snapshot_for_testing_or_legacy(
        self,
        device_snapshot,
    ) -> DeviceCatalogSnapshot:
        """Rebuild every catalog consumer from one device snapshot."""

        self._assert_catalog_ui_thread()
        if (
            self._session_shutdown_in_progress
            or self._shutdown_retry_required
            or self._session_shutdown_complete
        ):
            raise DeviceCatalogBusyError(("application shutdown in progress",))
        if self.device_manager is not None and not tuple(
            getattr(device_snapshot, "records", ())
        ):
            device_snapshot = replace(
                device_snapshot,
                generation=int(
                    getattr(self._applied_device_snapshot, "generation", 0)
                ),
            )

        if self._catalog_mutation_in_progress:
            raise DeviceCatalogBusyError(("catalog replacement in progress",))
        if bool(getattr(self.device_manager, "operation_in_progress", False)):
            raise DeviceCatalogBusyError(("device teardown in progress",))
        self._catalog_mutation_in_progress = True
        try:
            return self._apply_device_snapshot_transaction(device_snapshot)
        finally:
            self._catalog_mutation_in_progress = False

    def _apply_device_snapshot_transaction(self, device_snapshot):
        current_generation = int(
            getattr(self._applied_device_snapshot, "generation", 0)
        )
        proposed_generation = int(getattr(device_snapshot, "generation", 0))
        prepared = self._prepare_device_catalog_update(
            device_snapshot,
            operation="catalog refresh",
            device_id="",
            base_generation=current_generation,
            proposed_generation=proposed_generation,
        )
        staged_snapshot = prepared.staged_catalog_snapshot

        metadata_capture = self._capture_router_metadata_for_replacements(
            staged_snapshot.equipment
        )
        try:
            self._inject_router_metadata_for_replacements(
                staged_snapshot.equipment,
                metadata_capture,
            )
            button_plan = self._prepare_device_button_reconciliation(
                staged_snapshot.equipment
            )
        except Exception as apply_error:
            rollback_failures = []
            for operation, callback in (
                (
                    "detach staged router metadata",
                    lambda: self._detach_router_metadata_from_objects(
                        metadata_capture["replacement_objects"]
                    ),
                ),
                (
                    "restore router metadata attributes",
                    lambda: self._restore_router_metadata(metadata_capture),
                ),
            ):
                try:
                    callback()
                except Exception as rollback_error:
                    rollback_failures.append((operation, rollback_error))
            if rollback_failures:
                raise DeviceCatalogRollbackError(
                    apply_error,
                    rollback_failures,
                ) from apply_error
            raise

        old_snapshot = self._catalog_snapshot
        old_device_snapshot = self._applied_device_snapshot
        artificial_window = getattr(self, "artificial_channel_2d", None)
        old_artificial_selections = (
            artificial_window.ocx_nested_menu.name
            or artificial_window.ocx_nested_menu.unresolved_name,
            artificial_window.ocy_nested_menu.name
            or artificial_window.ocy_nested_menu.unresolved_name,
        )
        artificial_refreshed = False
        scanlist_refreshed = False
        installed = False
        button_commit_attempted = False
        publication_attempted = False
        removed_metadata_detached = False

        try:
            removed_metadata_detached = True
            self._detach_router_metadata_from_objects(
                metadata_capture["removed_objects"]
            )
            self._install_catalog_snapshot(staged_snapshot)
            self._applied_device_snapshot = device_snapshot
            installed = True

            if artificial_window is not None:
                artificial_refreshed = True
                artificial_window.refresh_channel_choices(
                    self._mutable_channel_maps(staged_snapshot.setter_channels)
                )

            scanlist_refreshed = True
            self._refresh_scanlist_catalog(staged_snapshot)
            button_commit_attempted = True
            self._commit_device_button_reconciliation(button_plan)
            publication_attempted = True
            self.command_router.publish_catalog(self.device_channel_catalog)
        except Exception as apply_error:
            rollback_failures = []

            def attempt_rollback(operation, callback):
                try:
                    callback()
                except Exception as rollback_error:
                    rollback_failures.append((operation, rollback_error))

            if button_commit_attempted:
                attempt_rollback(
                    "restore device buttons",
                    lambda: self._rollback_device_button_reconciliation(button_plan),
                )
            if installed:
                def restore_authoritative_snapshot():
                    self._install_catalog_snapshot(old_snapshot)
                    self._applied_device_snapshot = old_device_snapshot

                attempt_rollback(
                    "restore authoritative catalog snapshot",
                    restore_authoritative_snapshot,
                )
            if scanlist_refreshed:
                attempt_rollback(
                    "restore scan-list consumers",
                    lambda: self._refresh_scanlist_catalog(old_snapshot),
                )
            if artificial_refreshed:
                attempt_rollback(
                    "restore artificial-channel choices",
                    lambda: self._restore_artificial_channel_choices(
                        old_snapshot,
                        old_artificial_selections,
                    ),
                )
            attempt_rollback(
                "restore device window titles",
                lambda: self._restore_prepared_device_titles(button_plan),
            )
            attempt_rollback(
                "detach staged router metadata",
                lambda: self._detach_router_metadata_from_objects(
                    metadata_capture["replacement_objects"]
                ),
            )
            attempt_rollback(
                "restore router metadata attributes",
                lambda: self._restore_router_metadata(metadata_capture),
            )
            if removed_metadata_detached:
                attempt_rollback(
                    "restore removed router attachments",
                    lambda: self._restore_removed_router_attachments(metadata_capture),
                )
            if publication_attempted:
                attempt_rollback(
                    "republish previous router catalog",
                    lambda: self.command_router.publish_catalog(
                        self._mutable_router_catalog(old_snapshot)
                    ),
                )
            if rollback_failures:
                raise DeviceCatalogRollbackError(
                    apply_error,
                    rollback_failures,
                ) from apply_error
            raise

        self._finalize_device_button_reconciliation(button_plan)
        return staged_snapshot

    def make_equipment_info(self):
        record_generations = self._device_record_generations(
            self._applied_device_snapshot
        )
        for key, equipment in self.equips.items():

            set_variable, get_variable = self.make_variables_dictionary(
                equipment,
                key,
                device_generation=record_generations.get(key),
            )

            self.setter_equipment_info_for_scanning[key] = set_variable
            self.getter_equipment_info_for_scanning[key] = get_variable

            self.setter_equipment_info[key] = list(set_variable.keys())
            self.getter_equipment_info[key] = list(get_variable.keys())

    def make_variables_dictionary(
        self,
        equipment,
        equipment_label,
        *,
        device_generation=None,
    ):
        return self._discover_variables_dictionary(
            equipment,
            equipment_label,
            self.equips_set_channels.get(equipment_label),
            self.equips_get_channels.get(equipment_label),
            device_generation=device_generation,
        )

    def _discover_variables_dictionary(
        self,
        equipment,
        equipment_label,
        requested_set_channels,
        requested_get_channels,
        *,
        device_generation=None,
    ):
        setters, getters = discover_logic_channels(getattr(equipment, "logic", None))
        set_variables = {
            name: self._bind_manager_device_call(equipment_label, device_generation, method)
            for name, method in setters.items()
        }
        get_variables = {
            name: self._bind_manager_device_call(equipment_label, device_generation, method)
            for name, method in getters.items()
        }
        set_variables = self.filter_scan_channels(set_variables, requested_set_channels)
        get_variables = self.filter_scan_channels(get_variables, requested_get_channels)
        return set_variables, get_variables

    def _safe_signature(self, method):
        try:
            return inspect.signature(method)
        except (TypeError, ValueError):
            return None

    def filter_scan_channels(self, variables, requested_channels):
        """
        Keep only requested scan channels for one equipment label.

        - If requested_channels is None: keep all channels.
        - Unknown channels are silently skipped.
        - Accepts both plain names ("AO0") and prefixed names ("set_AO0"/"get_AO0").
        """
        if requested_channels is None:
            return variables

        normalized = set()
        for channel in requested_channels:
            if not isinstance(channel, str):
                continue
            name = channel.strip()
            if not name:
                continue
            if name.startswith("set_") or name.startswith("get_"):
                name = name[4:]
            normalized.add(name)

        return {key: value for key, value in variables.items() if key in normalized}

    def build_device_channel_catalog(self, setter_info=None, getter_info=None, equipment=None):
        if setter_info is None:
            setter_info = self.setter_equipment_info
        if getter_info is None:
            getter_info = self.getter_equipment_info
        if equipment is None:
            equipment = getattr(self, "equips", {}) or {}
        device_names = set(setter_info) | set(getter_info)
        catalog = {}
        for device_name in sorted(device_names):
            # Array getters (spectra, frames) are scan-only: the router reads
            # scalars, so autofocus, shift compensation and RouterIO users
            # never see them.
            try:
                array_names = set(
                    array_getter_specs(getattr(equipment.get(device_name), "logic", None))
                )
            except (TypeError, ValueError):
                array_names = set()
            catalog[device_name] = {
                "readable": [
                    name
                    for name in getter_info.get(device_name, [])
                    if name not in array_names
                ],
                "writable": list(setter_info.get(device_name, [])),
            }
        return catalog

    def _resolve_array_channel(self, channel):
        """``(logic, variable)`` for a scan channel, or ``None``."""
        best = None
        for label, equipment in (getattr(self, "equips", {}) or {}).items():
            if channel.startswith(f"{label}_") and (best is None or len(label) > len(best[0])):
                best = (label, equipment)
        if best is None:
            return None
        logic = getattr(best[1], "logic", None)
        if logic is None:
            return None
        return logic, channel[len(best[0]) + 1:]

    def refresh_device_catalog(self):
        snapshot = self.apply_device_snapshot(self._applied_device_snapshot)
        return self._mutable_router_catalog(snapshot)

    def get_device_channel_catalog(self):
        return self._mutable_router_catalog(self._catalog_snapshot)

    def inject_command_router_metadata(self):
        visited_objects = set()
        for device_label, equipment in self.equips.items():
            self._inject_command_router_into_object(
                equipment,
                device_label=device_label,
                visited_objects=visited_objects,
            )

        if hasattr(self, "artificial_channel_logic"):
            self._inject_command_router_into_object(
                self.artificial_channel_logic,
                device_label="artificial_channel",
                visited_objects=visited_objects,
            )

    def _inject_command_router_into_object(
        self,
        obj,
        *,
        device_label,
        visited_objects,
    ):
        if obj is None:
            return

        object_id = id(obj)
        if object_id in visited_objects:
            return
        visited_objects.add(object_id)

        configure_router = getattr(obj, "configure_command_router", None)
        configured_root = False
        if callable(configure_router):
            signature = self._safe_signature(configure_router)
            accepts_source_device = signature is not None and (
                "source_device" in signature.parameters
                or any(
                    parameter.kind == inspect.Parameter.VAR_KEYWORD
                    for parameter in signature.parameters.values()
                )
            )
            if accepts_source_device:
                configure_router(self.command_router, source_device=device_label)
            else:
                configure_router(self.command_router)
            configured_root = True

        try:
            obj.device_label = device_label
        except Exception:
            pass

        try:
            obj.command_router = self.command_router
        except Exception:
            pass

        if configured_root:
            return

        children_getter = getattr(obj, "command_router_children", None)
        if callable(children_getter):
            children = tuple(children_getter())
        else:
            children = (
                getattr(obj, "logic", None),
                getattr(obj, "hardware", None),
            )
        for child in children:
            if child is not None:
                self._inject_command_router_into_object(
                    child,
                    device_label=device_label,
                    visited_objects=visited_objects,
                )

    # def execute_default(self, val, master): #Mohamed Chamge
    #     """
    #     Execute default functions 
    #     wait - sleep for the giving second
    #     count - repeat the scan
    #     """
    #     for index, character in enumerate(master):
    #         if character == "_":
    #             variable = master[index + 1 : :]
    #     if variable == "wait":
    #         time.sleep(val)
    #     elif variable == "count":
    #         time.sleep(0.01)


    # Read and write info

    # def write_info(self, val, master):
    #     if np.isnan(val):
    #         return
    #     for key, equipment in self.setter_equipment_info_for_scanning.items():
    #         if key in master:  # key = lockin_0  master = lockin_0_amplitude
    #             time.sleep(0.01)
    #             variable = self.get_variable(master)
    #             equipment[variable](val)

    def write_info(self, val, master, source=WriteSource.SCAN):
        """Write ``val`` to channel ``master`` through the channel service.

        Returns True when the write ran, False when it was skipped (NaN),
        denied by a scan-range limit, or a compensated write was incomplete.
        ``source`` says who asked (ADR 006); nothing depends on it yet.
        """

        return self.channel_service.write(master, val, source).written

    def _setter_label_for_channel(self, channel):
        """Device label of a writable channel, as ``write_info`` resolves it.

        The first label in ``setter_equipment_info_for_scanning`` that the
        channel starts with, followed by an underscore; None when none does.
        """
        for label in self.setter_equipment_info_for_scanning:
            if channel.startswith(f"{label}_"):
                return label
        return None

    def channels_without_scan_limit(self, channels):
        """Physical channels in ``channels`` that have no active scan limit.

        Labels are resolved like ``write_info`` does.  Channels that are not
        physical device channels are skipped: the built-in ``default_*``
        setters, artificial channels and Shift Compensation channels; the
        physical writes they cause go through ``write_info`` and are what the
        limits apply to.  Channels missing from the catalog are skipped too
        (the scan reports those itself).  Each channel is listed once, in the
        order given.
        """
        virtual_labels = {"default", "artificial_channel", *SHIFT_COMPENSATION_GROUPS}
        limits = getattr(self, "active_scan_range_limits", {})
        missing = []
        for channel in dict.fromkeys(channels):
            label = self._setter_label_for_channel(channel)
            if label is None or label in virtual_labels:
                continue
            variable = self.get_variable(channel, label)
            if variable not in self.setter_equipment_info_for_scanning[label]:
                continue
            if (label, variable) not in limits:
                missing.append(channel)
        return missing

    # def get_variable(self, name):
    #     counter = False
    #     for index, character in enumerate(name):
    #         if character == "_":
    #             if counter:
    #                 return name[index + 1 : :]
    #             else:
    #                 counter = True
    
    def get_variable(self, full_name: str, equip_label: str) -> str:
        """
        Given a full channel name like 'nidaq_0_voltage'
        and its equipment label 'nidaq_0', return 'voltage'.
        Works for labels that contain zero-or-many underscores.
        """
        prefix = f"{equip_label}_"
        return full_name[len(prefix):]   # everything after the prefix

    # def read_info(self, slave):

    #     if slave == "none":
    #         result = np.nan
    #     else:
    #         for key, equipment in self.getter_equipment_info_for_scanning.items():
    #             if key in slave:
    #                 variable = self.get_variable(slave)
    #                 result = equipment[variable]()
    #             # result=equipment.read_info(slave[-1])

    #     return result

    def read_info(self, slave):
        """Read channel ``slave`` through the channel service."""

        return self.channel_service.read(slave)


    _serial_regex = re.compile(r"^(\d{4})_")      # “0000_ …”

    def _serial_folder(self) -> str:
        """
        Folder in which data files are stored, trimmed & normalised.
        Falls back to cwd if the text box is empty.
        """
        txt = ""
        if hasattr(self, "save_info_path"):
            if callable(getattr(self.save_info_path, "toPlainText", None)):
                txt = self.save_info_path.toPlainText()
            elif callable(getattr(self.save_info_path, "text", None)):
                txt = self.save_info_path.text()

        txt = txt.strip().strip('"')
        return os.path.normpath(txt) if txt else os.getcwd()

    def update_serial_counter(self):
        """
        Look at existing files and set ScanList.serial accordingly.
        """
        folder = self._serial_folder()
        if not os.path.isdir(folder):
            self.scanlist.serial.setValue(0)
            return

        max_found = -1
        for fname in os.listdir(folder):
            m = self._serial_regex.match(fname)
            if m:
                num = int(m.group(1))
                if num > max_found:
                    max_found = num

        self.scanlist.serial.setValue(max_found + 1 if max_found >= 0 else 0)

    def stop_equipments_for_scanning(self, device_ids=None):
        device_manager = getattr(self, "device_manager", None)
        if device_manager is not None:
            report = (
                device_manager.stop_for_scan()
                if device_ids is None
                else device_manager.stop_for_scan(device_ids)
            )
            self._raise_lifecycle_failures(report)
            return report
        selected_ids = None if device_ids is None else frozenset(device_ids)
        for name, equipment in self.equips.items():
            if selected_ids is not None and name not in selected_ids:
                continue
            if hasattr(equipment, "stop_scan"):
                equipment.stop_scan()

    def start_equipments(self, device_ids=None):
        device_manager = getattr(self, "device_manager", None)
        shutdown_started = bool(
            getattr(self, "_session_shutdown_in_progress", False)
            or getattr(self, "_shutdown_retry_required", False)
            or getattr(self, "_session_shutdown_complete", False)
            or (
                device_manager is not None
                and getattr(device_manager, "shutdown_started", False) is True
            )
        )
        if shutdown_started:
            return None
        self._force_stop_requested = False
        if device_manager is not None:
            report = (
                device_manager.start_after_scan()
                if device_ids is None
                else device_manager.start_after_scan(device_ids)
            )
            self._raise_lifecycle_failures(report)
            return report
        selected_ids = None if device_ids is None else frozenset(device_ids)
        for name, equipment in self.equips.items():
            if selected_ids is not None and name not in selected_ids:
                continue
            if hasattr(equipment, "start_scan"):
                equipment.start_scan()

    def force_stop_equipments(self, device_ids=None):
        self._force_stop_requested = True
        device_manager = getattr(self, "device_manager", None)
        if device_manager is not None:
            report = (
                device_manager.force_stop_all()
                if device_ids is None
                else device_manager.force_stop_for_scan(device_ids)
            )
            self._raise_lifecycle_failures(report)
            return report
        selected_ids = None if device_ids is None else frozenset(device_ids)
        for name, equipment in self.equips.items():
            if selected_ids is not None and name not in selected_ids:
                continue
            if hasattr(equipment, "force_stop"):
                equipment.force_stop()

    def _report_lifecycle_failures(self, report):
        if report is None:
            return
        for failure in getattr(report, "failures", ()):
            self.log_system_message(
                "ERROR",
                f"Device lifecycle failure: {failure.describe()}.",
            )

    def _raise_lifecycle_failures(self, report):
        self._report_lifecycle_failures(report)
        if getattr(report, "failures", ()):
            raise DeviceLifecycleError(report)

    def shutdown_session(self, *, timeout_ms=10000):
        """Quiesce scans and tear down all devices exactly once.

        This method intentionally does not ask for confirmation so the launcher
        can reuse it on abnormal event-loop exits. A timeout leaves devices and
        shared runtimes untouched because safe quiescence was not proven.
        """
        if self._session_shutdown_complete:
            return self._session_shutdown_report
        if self._session_shutdown_in_progress:
            raise RuntimeError("application shutdown is already in progress")
        self.log_system_message(
            "INFO",
            "Application shutdown retry initiated."
            if self._shutdown_retry_required
            else "Application shutdown initiated.",
        )
        manager = self.device_manager
        shutdown_guard = self._shutdown_guard
        guard_acquired_here = False
        if shutdown_guard is not None and bool(
            getattr(shutdown_guard, "released", False)
        ):
            shutdown_guard = None
        if manager is not None:
            begin_shutdown = getattr(manager, "begin_shutdown", None)
            if shutdown_guard is None and callable(begin_shutdown):
                # Admission closes before ScanList or either auxiliary window is
                # touched.  A refusal therefore leaves every UI surface intact.
                shutdown_guard = begin_shutdown()
                guard_acquired_here = True
            elif bool(getattr(manager, "operation_in_progress", False)):
                raise DeviceCatalogBusyError(("device teardown in progress",))

        ui_presealed = bool(self._ui_seal_widget_states)
        shutdown_side_effects_started = self._shutdown_retry_required
        try:
            self._set_ui_sealed(
                True,
                "application shutdown",
            )
            ui_presealed = True
            self._shutdown_guard = shutdown_guard
            self._session_shutdown_in_progress = True
            # From this boundary onward ScanList may have permanently stopped
            # threads and disabled editors.  Keep manager admission closed until
            # the exact teardown is retried successfully.
            self._shutdown_retry_required = True
            shutdown_side_effects_started = True
            self.scanlist.shutdown(timeout_ms=timeout_ms)

            if hasattr(self, "artificial_channel_2d"):
                self.artificial_channel_2d.close()
            if getattr(self, "shift_compensation_window", None) is not None:
                self.shift_compensation_window.close()
            if hasattr(self, "scan_range_window"):
                self.scan_range_window.close()

            if manager is not None:
                self._submitting_manager_teardown = True
                try:
                    report = manager.teardown_all()
                finally:
                    self._submitting_manager_teardown = False
                self._report_lifecycle_failures(report)
                self._session_shutdown_report = report
                if report.failures:
                    raise DeviceLifecycleError(report)
            else:
                self.force_stop_equipments()
                self.stop_equipments_for_scanning()
                for equipment in self.equips.values():
                    equipment.terminate_dev()
                    equipment.close()
                report = None

            self._session_shutdown_report = report
            self.channel_service.close()
            self._session_shutdown_complete = True
            self._shutdown_retry_required = False
            self._shutdown_guard = None
            self.log_system_message("INFO", "Application shutdown completed.")
            return report
        except Exception:
            if not shutdown_side_effects_started:
                if ui_presealed and self._manager_operation is None:
                    try:
                        self._set_ui_sealed(False)
                    except Exception as restore_error:
                        self.log_system_message(
                            "ERROR",
                            "Shutdown UI restoration failed: "
                            f"{type(restore_error).__name__}: {restore_error}.",
                        )
                if guard_acquired_here and shutdown_guard is not None:
                    shutdown_guard.release()
                self._shutdown_guard = None
                self._shutdown_retry_required = False
            else:
                self._shutdown_guard = shutdown_guard
                self._shutdown_retry_required = True
            raise
        finally:
            self._submitting_manager_teardown = False
            self._session_shutdown_in_progress = False

    def _start_async_shutdown(self, *, timeout_ms=10000):
        manager = self.device_manager
        begin_teardown = getattr(manager, "teardown_all_async", None)
        if not callable(begin_teardown):
            return None
        if self._session_shutdown_complete:
            return self._shutdown_operation
        if self._session_shutdown_in_progress:
            raise DeviceCatalogBusyError(("application shutdown in progress",))
        if bool(getattr(manager, "operation_in_progress", False)):
            raise DeviceCatalogBusyError(("device teardown in progress",))
        self.log_system_message(
            "INFO",
            "Application shutdown retry initiated."
            if self._shutdown_retry_required
            else "Application shutdown initiated.",
        )

        shutdown_guard = self._shutdown_guard
        guard_acquired_here = False
        if shutdown_guard is not None and bool(
            getattr(shutdown_guard, "released", False)
        ):
            shutdown_guard = None
        if shutdown_guard is None:
            begin_shutdown_guard = getattr(manager, "begin_shutdown", None)
            shutdown_guard = (
                begin_shutdown_guard()
                if callable(begin_shutdown_guard)
                else None
            )
            guard_acquired_here = shutdown_guard is not None

        ui_presealed = bool(self._ui_seal_widget_states)
        shutdown_side_effects_started = self._shutdown_retry_required
        try:
            # The manager's later teardown seal must be infallible with respect
            # to widget traversal: validate and apply the exact same UI seal
            # before ScanList.shutdown closes anything.  begin_manager_operation
            # subsequently binds the real operation to this existing seal.
            self._set_ui_sealed(
                True,
                "application shutdown",
            )
            ui_presealed = True
            self._shutdown_guard = shutdown_guard
            self._session_shutdown_in_progress = True
            self._async_shutdown_result_handled = False
            self._shutdown_operation = None
            # Calling ScanList.shutdown is the irreversible boundary.  A timeout,
            # auxiliary-window failure, or uncommitted manager operation after
            # this point must leave this same reservation active for retry.
            self._shutdown_retry_required = True
            shutdown_side_effects_started = True
            self.scanlist.shutdown(timeout_ms=timeout_ms)
            if hasattr(self, "artificial_channel_2d"):
                self.artificial_channel_2d.close()
            if getattr(self, "shift_compensation_window", None) is not None:
                self.shift_compensation_window.close()
            if hasattr(self, "scan_range_window"):
                self.scan_range_window.close()

            self._submitting_manager_teardown = True
            try:
                operation = (
                    begin_teardown(shutdown_guard)
                    if shutdown_guard is not None
                    else begin_teardown()
                )
            finally:
                self._submitting_manager_teardown = False
            self._shutdown_operation = operation
            if bool(getattr(operation, "done", False)):
                if not self._async_shutdown_result_handled:
                    QtCore.QTimer.singleShot(
                        0,
                        lambda operation=operation: self._finish_async_shutdown(
                            operation.result
                        ),
                    )
                elif not bool(
                    getattr(operation.result, "succeeded", False)
                ):
                    # A dispatch failure can complete synchronously inside the
                    # manager call and its signal handles the result before the
                    # operation is assigned here.  Do not retain that stale op.
                    self._shutdown_operation = None
            return operation
        except Exception:
            if not shutdown_side_effects_started:
                if ui_presealed and self._manager_operation is None:
                    try:
                        self._set_ui_sealed(False)
                    except Exception as restore_error:
                        self.log_system_message(
                            "ERROR",
                            "Shutdown UI restoration failed: "
                            f"{type(restore_error).__name__}: {restore_error}.",
                        )
                if guard_acquired_here and shutdown_guard is not None:
                    shutdown_guard.release()
                self._shutdown_guard = None
                self._shutdown_retry_required = False
            else:
                self._shutdown_guard = shutdown_guard
                self._shutdown_retry_required = True
            self._session_shutdown_in_progress = False
            raise

    def _finish_async_shutdown(self, result):
        if self._async_shutdown_result_handled:
            return
        self._async_shutdown_result_handled = True
        self._session_shutdown_report = result
        for failure in getattr(result, "failures", ()):
            self.log_system_message(
                "ERROR",
                f"Device shutdown failure: {failure.describe()}.",
            )
        error = getattr(result, "error", None)
        succeeded = bool(getattr(result, "succeeded", error is None))
        self._session_shutdown_in_progress = False
        if not succeeded:
            # An uncommitted teardown is retryable with the exact same manager
            # reservation.  Releasing it here would reopen calls against a UI
            # whose ScanList and auxiliary windows are already shut down.
            self._shutdown_retry_required = True
            self._shutdown_operation = None
            self.log_system_message(
                "ERROR",
                "Equipment shutdown did not complete safely: "
                f"{error or 'device lifecycle failure'}.",
            )
            QtWidgets.QMessageBox.critical(
                self,
                "Shutdown Delayed",
                "Equipment shutdown did not complete safely: "
                f"{error or 'device lifecycle failure'}",
            )
            return

        self._session_shutdown_complete = True
        self._shutdown_retry_required = False
        self._shutdown_guard = None
        self.log_system_message("INFO", "Application shutdown completed.")
        QtCore.QTimer.singleShot(0, self.close)


    def closeEvent(self, event: QtGui.QCloseEvent):          # <- keep the type
        if self._session_shutdown_complete:
            event.accept()
            return
        if self._session_shutdown_in_progress:
            event.ignore()
            return

        reply = QtWidgets.QMessageBox.question(
            self,
            "Confirm Exit",
            "Quit the application and disconnect all equipment?",
            QtWidgets.QMessageBox.StandardButton.Yes
            | QtWidgets.QMessageBox.StandardButton.No,
            QtWidgets.QMessageBox.StandardButton.No,         # default = “No”
        )

        if reply == QtWidgets.QMessageBox.StandardButton.Yes:
            try:
                if callable(
                    getattr(self.device_manager, "teardown_all_async", None)
                ):
                    self._start_async_shutdown()
                    event.ignore()
                    return
                self.shutdown_session()
            except (
                DeviceLifecycleError,
                DeviceManagerError,
                DeviceCatalogError,
                ScanListShutdownTimeoutError,
                ScanListShutdownStopError,
            ) as exc:
                self.log_system_message(
                    "ERROR",
                    "Equipment shutdown did not begin because safe quiescence "
                    f"could not be proven: {exc}.",
                )
                QtWidgets.QMessageBox.critical(
                    self,
                    "Shutdown Delayed",
                    "Equipment shutdown did not begin because safe quiescence "
                    f"could not be proven: {exc}",
                )
                event.ignore()
                return
            event.accept()                                   # actually close
        else:
            event.ignore()                                   # stay open

if __name__ == "__main__":
    app = QtWidgets.QApplication(sys.argv)
    window = MainWindow(info=ScanInfo)
    window.show()
    window.setWindowTitle("Main Window")
    app.exec()
